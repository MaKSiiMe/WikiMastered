"""Commandes slash Discord : demander une info au bot, ou une carte au sniper, sans ouvrir la console.

Un bot Discord (DISCORD_BOT_TOKEN) tourne dans le même processus que les workers : il lit la même base et passe
par le même client du site (mêmes écarts entre requêtes). Les webhooks gardent les messages du bot ; ce bot-ci
ne fait que répondre, et seulement à DISCORD_OWNER_ID.

- Lecture : /compte bilan, /compte roi, /compte solde, /vente positions, /vente en-cours, /marche prix, /collection avancement, /sniper recap.
- Actions : /sniper demander (confirmée par un bouton), /sniper demandes, /sniper annuler. Voir src/snipes.py.
- Pilotage : /bot etat (avec boutons), /bot pause, /bot reprise (src/pauses.py), /verif-faite. L'alerte « vérification
  anti-bot demandée » arrive avec un bouton « C'est fait » ; levée, elle passe au vert, sans bouton ni mention.
- Cartes : /cartes garder, /vente vendre, /cartes fiche, /sniper opportunites, /marche top, /echanges evaluer… et les boutons des messages de vente (src/discord_cards.py).
- Connecté, le bot envoie lui-même les messages à boutons, dans le salon de leur webhook ; déconnecté, ou sans accès
  à ce salon, ils repartent par le webhook, sans boutons. Jamais de message privé (choix du 28/10).
"""

from __future__ import annotations

import asyncio
import io
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from types import ModuleType

import discord
from discord import app_commands

from src import backup, pauses, showcases, snipes, tags
from src.charts import number, profit_bars
from src.core import colors, timeutils
from src.core.client import ApiError, server_message
from src.core.stats import network_brief
from src.core.timeutils import utcnow
from src import friends
from src.player_collection import scan as scan_player, summary as summary_player
from src.recap import STALE_AFTER
from src.roi import plural, roi_discord, wb
from src.workers.auction_sniper import AuctionSniper
from src.workers.inventory_manager import InventoryManager
from src.workers.base import Context, Worker
from src.workers import wishes
from src.workers.collection import progress_text, recent_cards, targets

log = logging.getLogger("wikimastered.discord")

TEXT_LIMIT = 3900  # description d'un embed : 4096 au plus, avec le bloc de code
CONFIRM_SECONDS = 120
RARITIES = ["C", "PC", "R", "SR", "UR", "L"]
COLOR, GREEN, ORANGE, RED, GREY = colors.INFO, colors.OK, colors.WARN, colors.ALERT, colors.OFF  # src/core/colors.py
# /bot pause et /bot reprise : ce qui est mis en pause (None : tous les workers, sauf la garde des sanctions).
# « ventes » arrête aussi la revente des positions du sniper : pour la défausse ou les doublons seuls, /cartes defausse et
# /cartes doublons.
PAUSE_TARGETS = {"sniper": ["sniper"], "ventes": ["inventory"], "cotes": ["value_scan"], "tout": None}
# Groupes des commandes slash, dans l'ordre de /menu : nom -> (émoji, description). Chaque commande est
# `/groupe sous-commande` (/sniper demander) ; /menu propose les mêmes en boutons ; /verif-faite reste seule.
COMMAND_GROUPS: dict[str, tuple[str, str]] = {
    "bot": ("🤖", "Santé du bot, pauses, sauvegarde"),
    "compte": ("💰", "Bilan, solde, valeur du compte, ROI"),
    "sniper": ("🎯", "Récap des enchères, cartes demandées au sniper"),
    "vente": ("🏷️", "Positions, ventes en cours, vendre une carte"),
    "marche": ("📈", "Prix d'une carte, cartes les plus chères, shiny en vente"),
    "cartes": ("🃏", "Fiche d'une carte, cartes gardées, doublons, défausse"),
    "collection": ("📚", "Avancement des collections, souhaits, amis"),
    "profil": ("🏆", "Vitrines et tags du profil"),
    "echanges": ("🤝", "Évaluer un échange, bilan des échanges"),
}
PAUSE_MINUTES = [("30 min", 30), ("1 h", 60), ("2 h", 120), ("6 h", 360), ("jusqu'à /bot reprise", 0)]
VERIFY_ID = "wm:verif-faite"  # bouton de l'alerte anti-bot, encore actif après un redémarrage du bot
WATCH_SECONDS = 15  # vérification anti-bot demandée : vue au plus tard après ce délai
# Boutons en mémoire : actifs jusqu'au redémarrage du bot (ceux de /bot etat, /compte valeur et des ventes survivent à un
# redémarrage : src/discord_cards.py, MessageButton). Une confirmation expire, elle (CONFIRM_SECONDS).
BUTTON_SECONDS: float | None = None


def paris(value: str | datetime | None) -> str:
    if not value:
        return "?"
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return f"{moment.astimezone(timeutils.PARIS):%d/%m %H:%M}"


# Jeton de réponse d'une commande périmé (15 min) : 50027 « Invalid Webhook Token », 10015 « Unknown Webhook ».
INTERACTION_EXPIRED = {50027, 10015}


def text_embed(title: str, text: str, *, code: bool = True) -> tuple[discord.Embed, discord.File | None]:
    """Embed du texte ; trop long, il est coupé et joint en entier dans un fichier."""
    file = None
    if len(text) > TEXT_LIMIT:
        file = discord.File(io.BytesIO(text.encode()), filename="detail.txt")
        text = text[:TEXT_LIMIT].rsplit("\n", 1)[0] + "\n… (la suite dans le fichier joint)"
    return discord.Embed(title=title, description=f"```\n{text}\n```" if code else text, color=COLOR), file


async def followup(interaction: discord.Interaction, content: str | None = None, **kwargs) -> None:
    """Suite d'une commande différée. Discord ne l'accepte que 15 min : au-delà (une longue lecture, comme
    /collection joueur le 16/11 : « 401 Invalid Webhook Token »), la réponse est postée dans le salon de la commande."""
    try:
        await interaction.followup.send(content, **kwargs)
    except (discord.NotFound, discord.HTTPException) as exc:
        if getattr(exc, "code", 0) not in INTERACTION_EXPIRED or interaction.channel is None:
            raise
        log.info("commande /%s : délai de réponse de Discord dépassé, réponse postée dans le salon",
                 interaction.command.name if interaction.command else "?")
        await interaction.channel.send(content, **kwargs)


async def reply(interaction: discord.Interaction, title: str, text: str, *, code: bool = True) -> None:
    embed, file = text_embed(title, text, code=code)
    extra = {"file": file} if file else {}
    if interaction.response.is_done():
        await followup(interaction, embed=embed, **extra)
    else:
        await interaction.response.send_message(embed=embed, **extra)


def ago(delta: timedelta) -> str:
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h {seconds % 3600 // 60:02d}"


def worker_cell(w: Worker, now: datetime, session_ok: bool) -> tuple[str, str | None]:
    """(case de /bot etat : « ✅ sniper 3 s », problème à détailler sous la grille ou None)."""
    if w.paused:
        return f"⏸️ {w.name}", None  # voulue (/bot pause, défausse coupée) : pas un problème
    if w.blocked:
        return f"🛑 {w.name}", f"{w.name} : {w.blocked}"
    stale = session_ok and w.next_due is not None and w.last_ok is not None and now - w.next_due > STALE_AFTER
    if stale:
        return f"❌ {w.name}", f"{w.name} : aucun passage depuis {ago(now - w.next_due)}"  # type: ignore[operator]
    if w.errors_in_a_row:
        return f"⚠️ {w.name}", (f"{w.name} : {plural(w.errors_in_a_row, 'erreur', 'erreurs')} de suite : "
                               f"{w.last_error[:120]}")
    if w.last_ok is None:
        return f"⏳ {w.name}", None
    return f"✅ {w.name} · {ago(now - w.last_ok)}", None


def state_embed(ctx: Context, workers: list[Worker], started_at: datetime) -> discord.Embed:
    """/bot etat : vert si tout va bien, orange si un worker ou la vérification anti-bot demande ton attention, rouge si
    le bot ne peut plus rien faire (session perdue, arrêt de la garde). Les workers en grille, le réseau en bas."""
    now = utcnow()
    client = ctx.client
    mode, _, spacing = ctx.settings.mode_label.partition(", ")
    expiry = client.session_expiry()
    auto = client.auto_refresh()
    session = (f"session valable jusqu'à {paris(expiry)[-5:]}" if expiry else "session : expiration inconnue") + \
        (" (auto)" if auto == "actif" else f" · renouvellement {auto}")
    lines = [f"{mode.capitalize()} · démarré il y a {ago(now - started_at)} · {session}"]
    color = GREEN
    if client.halted:
        lines.append(f"🛑 **Arrêté par la garde** : {client.halted}\nPour reprendre : `rm data/HALT` dans la console, "
                     "puis redémarre la stack.")
        color = RED
    if not client.session_ok:
        lines.append("❌ **Session en pause** : les workers attendent un nouveau cookie.")
        color = RED
    sniper = next((w for w in workers if isinstance(w, AuctionSniper)), None)
    if sniper is not None and sniper.antibot_since:
        lines.append(f"🛑 **Vérification anti-bot** demandée depuis {paris(sniper.antibot_since)} · "
                     f"{plural(sniper.antibot_missed, 'mise non placée', 'mises non placées')}. Fais-la dans ton "
                     "navigateur, puis « Vérification faite ».")
        color = RED if color == RED else ORANGE
    lines.append(f"💾 Sauvegarde {backup.describe(ctx.last_backup)}")
    if routes := client.paused_routes():
        lines.append("⏳ Routes du site en pause : " + ", ".join(f"{name} ({ago(timedelta(seconds=left))})"
                                                               for name, left in sorted(routes.items())))
    cells, problems = [], []
    for w in workers:
        cell, problem = worker_cell(w, now, client.session_ok)
        cells.append(cell)
        if problem and not (w is sniper and sniper.antibot_since):  # déjà dit au-dessus
            problems.append(f"• {problem}")
    if problems:
        lines += ["", "**À vérifier**", *problems]
        color = RED if color == RED else ORANGE
    embed = discord.Embed(title="État du bot", description="\n".join(lines)[:4000], color=color)
    per_column = -(-len(cells) // 3)
    for i in range(0, len(cells), per_column):
        embed.add_field(name="Workers" if i == 0 else "\u200b", value="\n".join(cells[i:i + per_column]), inline=True)
    if last := ctx.last_stats:
        embed.add_field(name="\u200b", inline=False,
                        value=f"🌐 Réseau ({last['seconds'] / 60:.0f} min) : {network_brief(last['net'])}")
    if spacing:
        embed.set_footer(text=spacing[:1].upper() + spacing[1:2048])
    return embed


Action = Callable[[discord.Interaction], Awaitable[None]]


class Buttons(discord.ui.View):
    """Boutons d'un message, pour le seul propriétaire : (libellé, style, action)."""

    def __init__(self, owner_id: int, buttons: list[tuple[str, discord.ButtonStyle, Action]],
                 timeout: float | None = BUTTON_SECONDS):
        super().__init__(timeout=timeout)
        self.owner_id = owner_id
        for label, style, action in buttons:
            button: discord.ui.Button = discord.ui.Button(label=label, style=style)
            button.callback = action  # type: ignore[method-assign]
            self.add_item(button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.owner_id


class VerifyButton(discord.ui.View):
    """Bouton « C'est fait » de l'alerte anti-bot : identifiant fixe, encore actif après un redémarrage."""

    def __init__(self, owner_id: int, action: Action):
        super().__init__(timeout=None)
        self.owner_id = owner_id
        self.action = action

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.owner_id

    @discord.ui.button(label="C'est fait", emoji="✅", style=discord.ButtonStyle.success, custom_id=VERIFY_ID)
    async def done(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.action(interaction)


def fields(lines: list[str], limit: int = 1024) -> list[str]:
    """Lignes regroupées en valeurs de champ d'embed (1024 caractères au plus chacune)."""
    out: list[str] = []
    for line in lines:
        if out and len(out[-1]) + 1 + len(line) <= limit:
            out[-1] += "\n" + line
        else:
            out.append(line[:limit])
    return out


def verify_embed(text: str) -> discord.Embed:
    """Réponse à « vérification faite » : verte si une vérification attendait, grise sinon."""
    return discord.Embed(title="✅ Vérification signalée" if text.startswith("👍") else "Rien à vérifier",
                         description=text.removeprefix("👍 "), color=GREEN if text.startswith("👍") else GREY)


def short_time(value: str | datetime | None) -> str:
    """« 03:53 » aujourd'hui, « 02/11 03:53 » un autre jour."""
    text = paris(value)
    return text[-5:] if text[:5] == f"{timeutils.now_local():%d/%m}" else text


def resumed_embed(resumed: list[str]) -> discord.Embed:
    if not resumed:
        return discord.Embed(title="Rien n'était en pause", color=GREY)
    return discord.Embed(title=f"▶️ Repris : {', '.join(resumed)}", color=GREEN)


POSITION_GROUPS = [("🏷️ En vente", ("posted", "uncertain", "simulated")), ("🕒 Programmées", ("scheduled", "waiting")),
                   ("⏳ Sans vente prévue", (None,))]


def positions_embed(rows) -> discord.Embed:
    """/vente positions : le capital immobilisé et le gain visé en tête, puis les positions par état de leur vente, une ligne
    chacune : achat → prix de vente (gain)."""
    if not rows:
        return discord.Embed(title="💼 Positions (0)", description="Aucune position détenue.", color=GREY)
    mixed = len({r["rarity"] for r in rows}) > 1
    groups: dict[str, list[str]] = {name: [] for name, _ in POSITION_GROUPS}
    target = 0
    for r in rows:
        name = next((n for n, statuses in POSITION_GROUPS if r["listing_status"] in statuses), POSITION_GROUPS[-1][0])
        label = f"{r['rarity'] or '?'} · " if mixed else ""
        label += f"**{r['title'][:50]}**" + (" ✨" if r["is_shiny"] else "") + (" *(simulée)*" if r["dry_run"] else "")
        if r["listing_price"]:
            target += r["listing_price"] - r["amount"]
            line = f"{label} · {wb(r['amount'])} → {wb(r['listing_price'])} WB " \
                   f"({wb(r['listing_price'] - r['amount'], True)})"
            if r["listing_status"] in POSITION_GROUPS[0][1] and r["listing_end"]:
                line += f" · fin {short_time(r['listing_end'])}"
        else:
            line = f"{label} · achetée {wb(r['amount'])} WB"
        groups[name].append(line)
    capital = sum(r["amount"] for r in rows if not r["dry_run"])
    embed = discord.Embed(title=f"💼 Positions ({len(rows)})", color=COLOR,
                          description=f"**{wb(capital)} WB** immobilisés · gain visé {wb(target, True)} WB")
    add_groups(embed, groups)
    return embed


LISTING_GROUPS = [("🏷️ En cours", ("posted",)), ("🕒 Programmées", ("scheduled",)), ("⏳ En attente d'une place", ("waiting",)),
                  ("❓ À vérifier", ("uncertain",)), ("🧪 Simulées", ("simulated",))]


def listings_embed(rows) -> discord.Embed:
    """/vente en-cours : par état (en cours, programmées…), une ligne par vente : prix, fin ou publication prévue."""
    if not rows:
        return discord.Embed(title="🏷️ Ventes (0)", description="Aucune vente programmée ni en cours.", color=GREY)
    mixed = len({r["rarity"] for r in rows}) > 1
    groups: dict[str, list[str]] = {name: [] for name, _ in LISTING_GROUPS}
    for r in rows:
        name = next((n for n, statuses in LISTING_GROUPS if r["status"] in statuses), LISTING_GROUPS[0][0])
        label = (f"{r['rarity'] or '?'} · " if mixed else "") + f"**{r['title'][:50]}** · {wb(r['base_amount'])} WB"
        if r["status"] in ("posted", "uncertain", "simulated") and r["target_end"]:
            label += f" · fin {short_time(r['target_end'])}"
        elif r["post_at"]:  # heure passée : elle attend qu'une place de vente se libère
            past = datetime.fromisoformat(r["post_at"]) <= utcnow()
            label += f" · {'attend une place depuis' if past else 'prévue'} {short_time(r['post_at'])}"
        groups[name].append(label)
    embed = discord.Embed(title=f"🏷️ Ventes ({len(rows)})", color=COLOR,
                          description=f"**{wb(sum(r['base_amount'] for r in rows))} WB** au prix de départ")
    add_groups(embed, groups)
    return embed


def add_groups(embed: discord.Embed, groups: dict[str, list[str]]) -> None:
    """Un bloc par groupe non vide (« 🕒 Programmées (22) »), coupé en champs de 1024 caractères ; au-delà de la
    limite d'un message (6000), la suite est remplacée par un renvoi."""
    used = len(embed.description or "") + len(embed.title or "")
    for name, lines in groups.items():
        for i, value in enumerate(fields(lines)):
            if used + len(value) > 5500:
                embed.add_field(name="\u200b", value="… et d'autres, trop pour un message", inline=False)
                return
            embed.add_field(name=f"{name} ({len(lines)})" if i == 0 else "\u200b", value=value, inline=False)
            used += len(value) + len(name)


def snipes_text(found: dict[str, snipes.Snipe]) -> str:
    if not found:
        return "Aucune carte demandée."
    return "\n".join(f"• **{s.label}** · depuis le {paris(s.added_at)}" + (f" · {s.progress}" if s.several else "")
                     for s in found.values())


class Confirm(discord.ui.View):
    """Boutons Confirmer / Annuler, pour le seul propriétaire."""

    def __init__(self, owner_id: int):
        super().__init__(timeout=CONFIRM_SECONDS)
        self.owner_id = owner_id
        self.value: bool | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.owner_id

    async def _answer(self, interaction: discord.Interaction, value: bool) -> None:
        self.value = value
        await interaction.response.defer()
        self.stop()

    @discord.ui.button(label="Confirmer", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._answer(interaction, True)

    @discord.ui.button(label="Annuler", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._answer(interaction, False)


class OwnerTree(app_commands.CommandTree):
    """Toutes les commandes, pour le seul DISCORD_OWNER_ID ; une erreur répond au lieu de rester muette."""

    def __init__(self, client: discord.Client, owner_id: int):
        super().__init__(client)
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        if interaction.type == discord.InteractionType.application_command:
            await interaction.response.send_message("Commandes réservées au propriétaire du bot.", ephemeral=True)
        return False

    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        if isinstance(error, app_commands.CheckFailure):
            return
        cause = getattr(error, "original", error)
        log.error("commande /%s : %s", interaction.command.name if interaction.command else "?", cause,
                  exc_info=cause)
        text = f"Erreur : {type(cause).__name__} : {cause}"[:1900]
        if interaction.response.is_done():
            await followup(interaction, text)
        else:
            await interaction.response.send_message(text)


def build_client(ctx: Context, workers: list[Worker], cli: ModuleType,
                 started_at: datetime | None = None) -> discord.Client:
    """`cli` : le module src.main (bilan, ROI, prix… comme les commandes de la console), passé par lui-même :
    lancé par `python -m src.main`, il n'est pas importable sous ce nom sans être rechargé."""
    s = ctx.settings
    started = started_at or utcnow()
    sniper = next((w for w in workers if isinstance(w, AuctionSniper)), None)
    intents = discord.Intents.none()
    intents.guilds = True
    client = discord.Client(intents=intents)
    tree = client.tree = OwnerTree(client, s.discord_owner_id)  # type: ignore[attr-defined]
    G = {name: app_commands.Group(name=name, description=description)  # groupes de commandes
         for name, (_emoji, description) in COMMAND_GROUPS.items()}
    guild = discord.Object(id=s.discord_guild_id) if s.discord_guild_id > 0 else None

    # ------------------------------------------------------------ pilotage (boutons et commandes)
    def verify(source: str) -> str:
        """Vérification anti-bot signalée faite ; `source` (bouton ou commande) va dans les logs."""
        inventory = next((w for w in workers if isinstance(w, InventoryManager)), None)
        if inventory is not None and inventory.verification_done():
            log.info("Discord : vérification signalée faite (%s), la prochaine mise en vente la teste", source)
            if sniper is None or not sniper.antibot_since:
                return "👍 Noté : la prochaine mise en vente teste la vérification."
        if sniper is None:
            log.info("Discord : vérification signalée faite (%s), sniper désactivé", source)
            return "Sniper désactivé : aucune vérification à tester."
        since = sniper.antibot_since
        if sniper.verification_done():
            log.info("Discord : vérification signalée faite (%s), demandée depuis %s, %d mise(s) non placée(s)",
                     source, paris(since), sniper.antibot_missed)
            return "👍 Noté : la prochaine mise teste la vérification. Je te préviens dès qu'une mise passe."
        log.info("Discord : vérification signalée faite (%s), mais aucune n'était en attente", source)
        return "Aucune vérification en attente : les mises passent."

    async def verify_pressed(interaction: discord.Interaction) -> None:
        # Réponse visible de toi seul : rien ne reste dans le salon.
        await interaction.response.send_message(embed=verify_embed(verify("bouton « C'est fait »")), ephemeral=True)

    def pause_label(name: str) -> str:
        worker = next((w for w in workers if w.name == name), None)
        return (worker.paused if worker else None) or ""

    def state_view() -> discord.ui.View:
        """Boutons de /bot etat, encore actifs après un redémarrage du bot."""
        buttons: list[tuple[str, int, str, discord.ButtonStyle]] = []
        if sniper is not None and sniper.antibot_since:
            buttons.append(("etatverif", 0, "✅ Vérification faite", discord.ButtonStyle.success))
        if sniper is not None:
            buttons.append(("etatreprise", 0, "▶️ Reprendre le sniper", discord.ButtonStyle.primary)
                           if pause_label("sniper") else
                           ("etatpause", 0, "⏸️ Pause sniper 1 h", discord.ButtonStyle.secondary))
        buttons.append(("etat", 0, "🔄 Actualiser", discord.ButtonStyle.secondary))
        return persistent_view(buttons)

    async def refresh(interaction: discord.Interaction, note: str = "") -> None:
        await interaction.response.edit_message(content=note or None, embed=state_embed(ctx, workers, started),
                                                view=state_view())

    async def verify_and_refresh(interaction: discord.Interaction, _ref: int = 0) -> None:
        await refresh(interaction, verify("bouton de /bot etat"))

    async def pause_sniper(interaction: discord.Interaction, _ref: int = 0) -> None:
        await pauses.pause(ctx, ["sniper"], utcnow() + timedelta(hours=1))
        log.info("Discord : sniper en pause 1 h")
        await refresh(interaction, "⏸️ Sniper en pause 1 h.")

    async def resume_sniper(interaction: discord.Interaction, _ref: int = 0) -> None:
        await pauses.resume(ctx, ["sniper"])
        log.info("Discord : sniper repris")
        await refresh(interaction, "▶️ Sniper repris.")

    # Alertes anti-bot à boutons (avec leur texte d'origine), modifiées quand elle est levée.
    antibot_alerts: list[tuple[discord.Message, discord.Embed]] = []

    async def edit_alerts(title: str, note: str, color: int | None) -> None:
        """Alertes anti-bot modifiées sur place, sans bouton : une modification ne mentionne personne (18/11 : gardées,
        plus supprimées)."""
        for message, original in antibot_alerts:
            embed = original.copy()
            embed.title = title
            embed.description = f"{original.description or ''}\n\n{note}"[:4096]
            if color is not None:
                embed.colour = discord.Colour(color)
            try:
                await message.edit(embed=embed, view=None)
            except discord.HTTPException as exc:  # supprimée à la main… : rien à faire
                log.info("Discord : alerte anti-bot non modifiée (%s)", exc)

    async def watch_antibot() -> None:
        """Vérification levée (une mise est passée) : les alertes anti-bot passent au vert, sans autre message (12/11 :
        « demandée » puis « levée » dans deux salons, une cinquantaine de fois en deux jours). Signalée faite mais une
        mise encore refusée : le sniper envoie une nouvelle alerte (« pas prise »)."""
        await client.wait_until_ready()
        while not client.is_closed():
            if antibot_alerts and (sniper is None or sniper.antibot_since is None):
                await edit_alerts("✅ Vérification levée", f"✅ Levée à {timeutils.now_local():%H:%M} : les mises "
                                  "passent de nouveau.", GREEN)
                antibot_alerts.clear()
            await asyncio.sleep(WATCH_SECONDS)

    channels: dict[str, discord.abc.Messageable | None] = {}

    async def channel_for(url: str) -> discord.abc.Messageable | None:
        """Salon d'un webhook (lu une fois) ; None : inaccessible au bot (salon privé…), le webhook l'envoie."""
        if url not in channels:
            try:
                hook = await discord.Webhook.from_url(url, client=client).fetch()
                channel = client.get_channel(hook.channel_id) or await client.fetch_channel(hook.channel_id)
                channels[url] = channel  # type: ignore[assignment]
            except (discord.HTTPException, ValueError) as exc:
                log.warning("Discord : salon du webhook illisible (%s), messages par le webhook sans boutons", exc)
                channels[url] = None
        return channels[url]

    def view_for(actions: dict | None) -> discord.ui.View | None:
        if actions and actions.get("kind") == "antibot":
            return VerifyButton(s.discord_owner_id, verify_pressed)
        return message_view(actions) if actions else None

    async def with_buttons(actions: dict | None, embed: dict, url: str, mention: str = "") -> str | None:
        """Message envoyé par le bot dans le salon du webhook, avec ses boutons (sans `actions` : sans boutons, mais
        modifiable ensuite) ; None : le webhook l'enverra."""
        view = view_for(actions)
        if (actions and view is None) or not url or not client.is_ready():
            return None
        target = await channel_for(url)
        if target is None:
            return None
        try:
            message = await target.send(content=mention or None, embed=discord.Embed.from_dict(embed), view=view)
        except discord.Forbidden:  # le bot ne peut pas écrire dans ce salon : le webhook, sans boutons
            log.warning("Discord : pas le droit d'écrire dans le salon du webhook, messages sans boutons")
            channels[url] = None
            return None
        if actions and actions.get("kind") == "antibot":
            antibot_alerts.append((message, discord.Embed.from_dict(embed)))
        return str(message.id)

    async def bot_edit(url: str, message_id: str, embed: dict, actions: dict | None) -> bool:
        """Message du bot modifié (celui d'une position) ; False : introuvable ou bot pas prêt, il sera republié."""
        target = await channel_for(url) if client.is_ready() else None
        if target is None:
            return False
        try:
            await target.get_partial_message(int(message_id)).edit(  # type: ignore[attr-defined]
                embed=discord.Embed.from_dict(embed), view=view_for(actions))
        except discord.HTTPException as exc:
            log.info("Discord : message %s non modifié (%s), republié", message_id, exc)
            return False
        return True

    async def bot_delete(url: str, message_id: str) -> bool:
        target = await channel_for(url) if client.is_ready() else None
        if target is None:
            return False
        try:
            await target.get_partial_message(int(message_id)).delete()  # type: ignore[attr-defined]
        except discord.HTTPException:
            return False
        return True

    from src.discord_cards import message_view, persistent_view, register  # importe ce module : déjà chargé

    register(client, tree, ctx, workers, G)
    client.wm_handlers.update({  # type: ignore[attr-defined]  # boutons de /bot etat (persistants)
        "etat": lambda interaction, _ref: refresh(interaction), "etatverif": verify_and_refresh,
        "etatpause": pause_sniper, "etatreprise": resume_sniper})

    async def setup_hook() -> None:
        client.add_view(VerifyButton(s.discord_owner_id, verify_pressed))  # boutons envoyés avant un redémarrage
        if guild:
            tree.copy_global_to(guild=guild)
        synced = await tree.sync(guild=guild)
        log.info("Discord : %d commande(s) enregistrée(s) %s", len(synced),
                 "sur le serveur" if guild else "(globales : jusqu'à 1 h avant d'apparaître)")
        if sniper is not None:
            client.watch_task = asyncio.create_task(watch_antibot())  # type: ignore[attr-defined]
        ctx.notifier.with_buttons = with_buttons
        ctx.notifier.bot_edit = bot_edit
        ctx.notifier.bot_delete = bot_delete
    client.setup_hook = setup_hook  # type: ignore[method-assign]

    @G["bot"].command(name="etat", description="Santé du bot : session, vérification anti-bot, workers, pauses")
    async def etat(interaction: discord.Interaction) -> None:
        await interaction.response.send_message(embed=state_embed(ctx, workers, started), view=state_view())

    @G["bot"].command(name="sauvegarde", description="Sauvegarder la base maintenant (avant un gros changement)")
    async def sauvegarde(interaction: discord.Interaction) -> None:
        if not s.backup_enabled:
            await interaction.response.send_message(embed=discord.Embed(
                title="Sauvegardes désactivées", description="BACKUP_ENABLED=false : aucune sauvegarde n'est faite.",
                color=GREY))
            return
        await interaction.response.defer(thinking=True)
        try:
            result = await backup.run_backup(ctx)
        except Exception as exc:  # noqa: BLE001 - l'erreur est dite à l'utilisateur
            log.exception("Sauvegarde demandée impossible")
            await followup(interaction, embed=discord.Embed(
                title="❌ Sauvegarde impossible", description=f"{type(exc).__name__} : {exc}"[:4000], color=RED))
            return
        embed = discord.Embed(title="💾 Sauvegarde faite", color=GREEN,
                              description=f"`{result.path.name}`\n{result.size >> 20} Mo (base {result.db_size >> 20} "
                                          f"Mo) en {result.seconds:.0f} s")
        embed.set_footer(text=f"{s.backup_keep_count} sauvegardes gardées au plus")
        await followup(interaction, embed=embed)

    @tree.command(name="verif-faite", description="Vérification anti-bot faite : les mises reprennent sans attendre")
    async def verif_faite(interaction: discord.Interaction) -> None:
        await interaction.response.send_message(embed=verify_embed(verify("/verif-faite")), ephemeral=True)

    @G["bot"].command(name="pause", description="Mettre le sniper, les ventes ou tout le bot en pause")
    @app_commands.describe(quoi="sniper par défaut", duree="1 h par défaut")
    @app_commands.choices(quoi=[app_commands.Choice(name=n, value=n) for n in PAUSE_TARGETS],
                          duree=[app_commands.Choice(name=n, value=m) for n, m in PAUSE_MINUTES])
    async def pause(interaction: discord.Interaction, quoi: app_commands.Choice[str] | None = None,
                    duree: app_commands.Choice[int] | None = None) -> None:
        what = quoi.value if quoi else "sniper"
        minutes = duree.value if duree else 60
        names = PAUSE_TARGETS[what] or [w.name for w in workers]
        until = utcnow() + timedelta(minutes=minutes) if minutes else None
        paused = await pauses.pause(ctx, [n for n in names if any(w.name == n for w in workers)], until)
        if not paused:
            await interaction.response.send_message(embed=discord.Embed(
                title="Rien à mettre en pause", description=f"« {what} » n'est pas actif.", color=GREY))
            return
        log.info("Discord : pause de %s jusqu'à %s", ", ".join(paused), until or "/bot reprise")
        end = f"Jusqu'à {until.astimezone(timeutils.PARIS):%H:%M}" if until else "Jusqu'à /bot reprise"
        embed = discord.Embed(title=f"⏸️ En pause : {', '.join(paused)}", color=GREY,
                              description=f"{end}.\nLes mises déjà placées et les ventes en cours continuent ; leurs "
                                          "résultats sont relus à la reprise.")

        async def resume_now(button_interaction: discord.Interaction) -> None:
            resumed = await pauses.resume(ctx, paused)
            log.info("Discord : reprise de %s (bouton)", ", ".join(resumed) or "rien")
            await button_interaction.response.edit_message(embed=resumed_embed(resumed), view=None)

        await interaction.response.send_message(embed=embed, view=Buttons(s.discord_owner_id, [
            ("▶️ Reprendre", discord.ButtonStyle.primary, resume_now)]))

    @G["bot"].command(name="reprise", description="Reprendre ce qui est en pause")
    @app_commands.describe(quoi="tout par défaut")
    @app_commands.choices(quoi=[app_commands.Choice(name=n, value=n) for n in PAUSE_TARGETS])
    async def reprise(interaction: discord.Interaction, quoi: app_commands.Choice[str] | None = None) -> None:
        names = PAUSE_TARGETS[quoi.value] if quoi else None
        resumed = await pauses.resume(ctx, names)
        log.info("Discord : reprise de %s", ", ".join(resumed) or "rien")
        await interaction.response.send_message(embed=resumed_embed(resumed))

    @client.event
    async def on_ready() -> None:
        log.info("Discord : connecté en tant que %s", client.user)

    async def title_choices(_interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        if len(current) < 2:
            return []
        return [app_commands.Choice(name=t[:100], value=t[:100]) for t in await ctx.db.known_titles(current)]

    # ------------------------------------------------------------ lecture
    @G["compte"].command(name="bilan", description="Le bilan du jour, comme celui du soir")
    async def bilan(interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        report = await cli.daily_report_parts(ctx)
        embed = discord.Embed(title=f"📊 Bilan du {timeutils.now_local():%d/%m} · {timeutils.now_local():%H:%M}",
                              description=report.description, color=COLOR)
        for name, value in report.columns:
            embed.add_field(name=name, value=value[:1024] or "—", inline=True)
        for name, value in report.sections:
            embed.add_field(name=name, value=value[:1024] or "—", inline=False)
        await followup(interaction, embed=embed)

    @G["compte"].command(name="roi", description="Bénéfice et ROI des reventes, jour par jour")
    @app_commands.describe(jours="nombre de jours, aujourd'hui compris (7 par défaut)")
    async def roi(interaction: discord.Interaction, jours: app_commands.Range[int, 1, 60] = 7) -> None:
        report = await cli.roi_report(ctx, jours)
        head, columns, days = roi_discord(report)
        profit = report.totals.profit
        embed = discord.Embed(title=f"📈 ROI des reventes · {plural(jours, 'jour')}", description=head,
                              color=GREEN if profit > 0 else RED if profit < 0 else GREY)
        for name, value in columns:
            embed.add_field(name=name, value=value, inline=True)
        for i, value in enumerate(fields(days)):
            embed.add_field(name="Par jour" if i == 0 else "\u200b", value=value, inline=False)
        files = []
        if len(report.days) >= 2:  # une barre par jour, sous le texte
            png = await asyncio.to_thread(
                profit_bars, [d.day for d in report.days], [d.profit for d in report.days],
                "Bénéfice des reventes par jour",
                f"{number(report.totals.profit, True)} WB · {number(report.per_day, True)} / jour")
            files = [discord.File(io.BytesIO(png), filename="roi.png")]
            embed.set_image(url="attachment://roi.png")
        await interaction.response.send_message(embed=embed, files=files)

    @G["compte"].command(name="solde", description="Solde du compte et capital immobilisé dans les positions")
    async def solde(interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        balance = await ctx.api.balance()
        held = await ctx.db.positions_summary()
        embed = discord.Embed(title=f"💰 Solde : {wb(balance)} WB", color=COLOR)
        embed.add_field(name="Positions", inline=True,
                        value=f"{wb(held['real_cost'])} WB ({plural(held['real_count'], 'carte')})")
        embed.add_field(name="Solde + positions", value=f"**{wb(balance + held['real_cost'])} WB**", inline=True)
        embed.set_footer(text="/compte valeur : la valeur complète du compte (cartes, ventes en cours)")
        await followup(interaction, embed=embed)

    @G["vente"].command(name="positions", description="Cartes achetées pour la revente, pas encore revendues")
    async def positions(interaction: discord.Interaction) -> None:
        await interaction.response.send_message(embed=positions_embed(await ctx.db.held_positions()))

    @G["vente"].command(name="en-cours", description="Ventes programmées et en cours")
    async def ventes(interaction: discord.Interaction) -> None:
        await interaction.response.send_message(embed=listings_embed(await ctx.db.open_listings()))

    @G["marche"].command(name="prix", description="Ventes observées d'une carte, estimation du bot, ventes en cours")
    @app_commands.describe(titre="titre exact de la carte", shiny="exemplaires shiny seulement (non par défaut)")
    @app_commands.autocomplete(titre=title_choices)
    async def prix(interaction: discord.Interaction, titre: str, shiny: bool = False) -> None:
        await interaction.response.defer(thinking=True)
        known = await ctx.db.known_titles(titre, limit=10)
        exact = next((t for t in known if t.casefold() == titre.strip().casefold()), None)
        if exact is None and known:  # « hitler » : les titres exacts qui le contiennent
            await reply(interaction, "Quelle carte ?", f"Pas de carte « {titre} » exactement. Titres vus sur le "
                        "marché :\n" + "\n".join(f"• {t}" for t in known) + "\n\nRelance /marche prix en choisissant "
                        "dans la liste qui s'affiche pendant la frappe.", code=False)
            return
        name = f"{exact or titre} ✨" if shiny else exact or titre
        embed, file = text_embed(name[:250], await cli.prices_status(ctx, exact or titre, md=True, shiny=shiny),
                                 code=False)
        embed.set_footer(text=cli.PRICES_FOOTER)
        from src.discord_cards import card_image  # même module chargé par build_client
        if image := await card_image(ctx, exact or titre):
            embed.set_thumbnail(url=image)
        await followup(interaction, embed=embed, **({"file": file} if file else {}))

    @G["collection"].command(name="avancement", description="Avancement des collections et cartes manquantes")
    async def collection(interaction: discord.Interaction) -> None:
        state = await ctx.db.kv_get("collection")
        if not state:
            await interaction.response.send_message(embed=discord.Embed(
                title="📅 Collection", description="Pas encore lue : le worker collection la lit au démarrage.",
                color=GREY))
            return
        by_key = targets(ctx)
        progress = progress_text(state)
        missing = [by_key.get(k, k) for k in state["missing"]]
        lines = progress[1:] if len(progress) == 1 else []
        recent = recent_cards(state, utcnow())
        if recent:
            names = ", ".join(f"{by_key.get(k, k)} ({at.astimezone(timeutils.PARIS):%d/%m})" for at, k in recent[:5])
            lines.append(f"+{len(recent)} en 7 jours · dernières : {names}{'…' if len(recent) > 5 else ''}")
        else:
            lines.append("Aucune nouvelle carte en 7 jours")
        if missing:
            lines.append(f"\n**Manquantes ({len(missing)})** : " + ", ".join(missing))
        embed = discord.Embed(title="📅 " + (progress[0] if len(progress) == 1 else "Collection"),
                              description="\n".join(([*progress, ""] if len(progress) > 1 else []) + lines)[:4000],
                              color=COLOR if missing else GREEN)
        embed.set_footer(text=f"Plafond par carte manquante : {s.collection_max_price} WB · /collection plafond")
        await interaction.response.send_message(embed=embed)

    @G["collection"].command(name="joueur", description="Collection publique d'un joueur, comparée à notre liste de GIF")
    @app_commands.describe(pseudo="pseudo du joueur", etiquette="tag_id d'une de ses étiquettes (toute la collection sinon)")
    async def player_collection(interaction: discord.Interaction, pseudo: str, etiquette: str = "") -> None:
        await interaction.response.defer(thinking=True)
        try:
            state = await scan_player(ctx, pseudo.strip(), etiquette.strip())
        except ApiError as exc:
            await followup(interaction, embed=discord.Embed(
                title=f"🔎 Collection de {pseudo}", description=f"Lecture refusée : {exc}", color=colors.WARN))
            return
        await followup(interaction, embed=discord.Embed(title=f"🔎 Collection de {pseudo}",
                                                            description=summary_player(state)[:4000], color=COLOR))

    @G["collection"].command(name="amis", description="Cartes de ta liste de souhaits que possèdent tes amis (rien ne leur est envoyé)")
    @app_commands.describe(pseudo="le détail pour cet ami : valeur, doublons, offre équilibrée",
                           actualiser="relire le site, sinon la liste de moins d'une heure est reprise")
    async def friends_missing(interaction: discord.Interaction, pseudo: str = "", actualiser: bool = False) -> None:
        await interaction.response.defer(thinking=True)
        name = pseudo.strip()
        title = f"🤝 Ta liste de souhaits chez {name}" if name else "🤝 Ta liste de souhaits chez tes amis"
        try:
            text = friends.friend_text(await friends.friend_cards(ctx, name)) if name else \
                friends.overview_text(await friends.overview(ctx, actualiser))
        except ApiError as exc:
            await followup(interaction, embed=discord.Embed(title=title, description=f"Lecture refusée : {exc}",
                                                                color=colors.WARN))
            return
        embed = discord.Embed(title=title, description=text[:4000], color=COLOR)
        embed.set_footer(text="Rien n'est envoyé à tes amis : l'échange se propose sur le site"
                              + ("" if name else " · /collection amis pseudo pour le détail"))
        await followup(interaction, embed=embed)

    @G["sniper"].command(name="recap", description="Récap des enchères misées par le sniper")
    @app_commands.describe(heures="période, en heures (24 par défaut)")
    async def sniper_report(interaction: discord.Interaction, heures: app_commands.Range[float, 1, 168] = 24) -> None:
        until = utcnow()
        since = until - timedelta(hours=heures)
        _, summary, _ = await cli.sniper_report(ctx.db, since, until, s.market_fee_ratio)
        embed = discord.Embed(title=f"🎯 Sniper · {plural(heures, 'dernière heure', 'dernières heures')}",
                              description=summary[:4000], color=COLOR)
        embed.set_footer(text=f"Du {paris(since)} au {paris(until)} · le détail de chaque enchère dans le récap de "
                              f"{s.report_sniper_time:%H:%M}")
        await interaction.response.send_message(embed=embed)

    # ------------------------------------------------------------ actions
    @G["sniper"].command(name="demander", description="Demander une carte au sniper : il la mise jusqu'à ta mise maximale")
    @app_commands.describe(titre="titre exact de la carte", prix_max="mise maximale en WB",
                           rarete="une seule rareté (toutes par défaut)",
                           shiny="shiny seulement (non par défaut : shiny ou non)",
                           nombre="exemplaires voulus (1 par défaut ; 0 : tous, avec un budget)",
                           budget="total à dépenser en WB (obligatoire si nombre = 0)")
    @app_commands.autocomplete(titre=title_choices)
    @app_commands.choices(rarete=[app_commands.Choice(name=r, value=r) for r in RARITIES])
    async def snipe(interaction: discord.Interaction, titre: str, prix_max: app_commands.Range[int, 1, 100_000],
                    rarete: app_commands.Choice[str] | None = None, shiny: bool = False,
                    nombre: app_commands.Range[int, 0, 100] = 1,
                    budget: app_commands.Range[int, 0, 1_000_000] = 0) -> None:
        if nombre == 0 and not budget:
            await interaction.response.send_message("⚠️ Pour acheter tous les exemplaires (nombre 0), donne un budget.",
                                                    ephemeral=True)
            return
        rarity = rarete.value if rarete else ""
        notes = []
        if titre.casefold() not in {t.casefold() for t in await ctx.db.known_titles(titre, limit=200)}:
            notes.append("⚠️ Jamais vue sur le marché par le bot : vérifie le titre exact.")
        if sniper is None:
            notes.append("⚠️ Sniper désactivé (SNIPER_ENABLED) : rien ne sera misé.")
        elif not s.is_live("collection_bid"):
            notes.append("ℹ️ Mises de collection simulées (DRY_RUN / SIMULATE) : la mise sera simulée.")
        asked = snipes.Snipe(titre, prix_max, rarity, shiny=shiny, quantity=nombre, budget=budget)
        label = asked.label
        outcome = "Gagnée, elle est gardée, pas revendue."
        if asked.several:
            outcome = (f"{'Tous les exemplaires' if not nombre else f'{nombre} exemplaires'}, une vente à la fois"
                       + (f", **{wb(budget)} WB** au total au plus" if budget else "")
                       + ". La carte est gardée (ni vendue ni défaussée, y compris tes exemplaires actuels) : "
                         "/cartes liberer pour la revendre. Chaque mise compte dans le quota de la vérification.")
        embed = discord.Embed(title=f"🎯 Demander {label} ?", color=ORANGE if notes else COLOR,
                              description="\n".join([f"Le sniper la mise au minimum, jusqu'à **{wb(prix_max)} WB**. "
                                                     + outcome, *notes]))
        await interaction.response.defer()
        from src.discord_cards import card_image  # même module chargé par build_client
        if image := await card_image(ctx, titre):
            embed.set_thumbnail(url=image)
        view = Confirm(s.discord_owner_id)
        await interaction.edit_original_response(embed=embed, view=view)  # le message modifié ensuite
        await view.wait()
        if not view.value:
            embed.title = "Demande annulée" if view.value is False else "Demande annulée (pas de réponse)"
            embed.color = GREY
            await interaction.edit_original_response(embed=embed, view=None)
            return
        added = await snipes.add(ctx.db, titre, prix_max, rarity, shiny, nombre, budget)
        if sniper is not None:
            await sniper.reload_snipes()
        log.info("Discord : carte demandée %s", added.label)
        embed.title, embed.color = f"🎯 Carte demandée : {added.label}", GREEN
        await interaction.edit_original_response(embed=embed, view=None)

    @G["sniper"].command(name="demandes", description="Cartes demandées au sniper")
    async def snipes_list(interaction: discord.Interaction) -> None:
        found = await snipes.load(ctx.db)
        embed = discord.Embed(title=f"🎯 Cartes demandées ({len(found)})", description=snipes_text(found)[:4000],
                              color=COLOR if found else GREY)
        embed.set_footer(text="/sniper demander pour en ajouter une · /sniper annuler pour en retirer une")
        await interaction.response.send_message(embed=embed)

    @G["collection"].command(name="souhaits", description="Cartes de ta liste de souhaits suivies par le sniper, et leur plafond")
    async def souhaits(interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        text = await wishes.overview_text(ctx)
        embed = discord.Embed(title="💫 Cartes souhaitées", description=text[:4000],
                              color=COLOR if s.wish_max_price > 0 else GREY)
        embed.set_footer(text="Ajoute ou retire une carte dans ta liste de souhaits du site. /sniper demander pour un prix "
                              "choisi par toi.")
        await followup(interaction, embed=embed)

    @G["profil"].command(name="vitrines", description="Tes vitrines du profil : disposition et cartes")
    async def vitrines(interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        try:
            text = showcases.overview(showcases.parse(await ctx.api.showcase()))
        except ApiError as exc:
            text = f"Vitrines illisibles : {exc}"
        embed = discord.Embed(title="🏆 Vitrines", description=text[:4000], color=COLOR)
        embed.set_footer(text="/profil vitrine pour en remplir une avec ton meilleur exemplaire de chaque carte.")
        await followup(interaction, embed=embed)

    @G["profil"].command(name="vitrine", description="Remplir une vitrine avec ton meilleur exemplaire de chaque carte")
    @app_commands.describe(numero="vitrine à remplir (1 à 10 ; une de plus tous les 5 000 exemplaires)",
                           disposition="disposition de la vitrine", nom="nom affiché (vide : aucun)",
                           cartes="titres exacts, dans l'ordre, séparés par des points-virgules",
                           legendes="Ligne du temps : une date par carte, séparées par des points-virgules")
    @app_commands.choices(disposition=[app_commands.Choice(name=f"{v.label} ({v.min}" + (f"-{v.max}" if v.max != v.min
                                                                                           else "") + " cartes)", value=k)
                                       for k, v in showcases.LAYOUTS.items()])
    async def vitrine(interaction: discord.Interaction, numero: app_commands.Range[int, 1, 10],
                      disposition: app_commands.Choice[str], cartes: str, nom: str = "",
                      legendes: str = "") -> None:
        titles, captions = showcases.split(cartes), showcases.split(legendes)
        if problem := showcases.check(disposition.value, titles, captions):
            await interaction.response.send_message(f"⚠️ {problem}", ephemeral=True)
            return
        await interaction.response.defer()
        copies, missing = [], []
        for title in titles:
            if copy := await showcases.best_copy(ctx, title):
                copies.append(copy)
            else:
                missing.append(title)
        lines = [f"{i}. {c.title} ({c.rarity}{' ✨' if c.is_shiny else ''})" for i, c in enumerate(copies, 1)]
        if missing:
            embed = discord.Embed(title="⚠️ Cartes introuvables dans ta collection", color=ORANGE,
                                  description="\n".join(f"• {t}" for t in missing)
                                              + "\n\nVérifie le titre exact : rien n'est enregistré.")
            await interaction.edit_original_response(embed=embed)
            return
        label = showcases.LAYOUTS[disposition.value].label
        embed = discord.Embed(title=f"🏆 Vitrine {numero} : {nom or 'sans nom'} ({label}) ?", color=COLOR,
                              description="\n".join(lines) + "\n\nElle remplace la vitrine actuelle de ce numéro.")
        if not s.is_live("showcase_gallery"):
            embed.description += "\nℹ️ Écritures simulées (DRY_RUN / SIMULATE) : rien ne sera enregistré."
        view = Confirm(s.discord_owner_id)
        await interaction.edit_original_response(embed=embed, view=view)
        await view.wait()
        if not view.value:
            embed.title, embed.color = "Vitrine non modifiée", GREY
            await interaction.edit_original_response(embed=embed, view=None)
            return
        try:
            result = await ctx.api.save_gallery(numero - 1, disposition.value, nom.strip() or None,
                                                [c.id for c in copies], [c or None for c in captions] or
                                                [None] * len(copies))
            ok, why = result.ok or result.dry_run, server_message(result.payload)
        except ApiError as exc:
            ok, why = False, str(exc)
        log.info("Discord : vitrine %d (%s, %d cartes) %s", numero, disposition.value, len(copies),
                 "enregistrée" if ok else f"refusée ({why})")
        embed.title = f"🏆 Vitrine {numero} enregistrée" if ok else f"⚠️ Vitrine {numero} refusée : {why}"
        embed.color = GREEN if ok else ORANGE
        await interaction.edit_original_response(embed=embed, view=None)

    @G["profil"].command(name="tags", description="Tes tags du site (couleur, émoji) ; créer ou harmoniser ceux du bot")
    @app_commands.describe(creer="créer sur le site les tags que le bot pose et qui manquent (confirmation)",
                           harmoniser="donner aux tags du site l'émoji et la couleur de config/themes.yaml "
                                      "(confirmation)")
    async def etiquettes(interaction: discord.Interaction, creer: bool = False, harmoniser: bool = False) -> None:
        await interaction.response.defer()
        try:
            status, found = await tags.site_tags(ctx)
        except ApiError as exc:
            status, found = 0, []
            log.warning("Discord : tags illisibles : %s", exc)
        if status != 200:
            await interaction.edit_original_response(content=f"⚠️ Tags illisibles (HTTP {status}) : "
                                                             "SUPABASE_ANON_KEY et la session sont nécessaires.")
            return
        todo = tags.missing(found, tags.wanted(ctx))
        changes = tags.restyles(found, tags.styles())
        todo_text = "\n".join(f"• {t.label} · `{t.color}`" for t in todo)
        change_text = "\n".join(f"• {c.old_name} `{c.old_color or '—'}` → {c.name} `{c.color}`" for c in changes)
        embed = discord.Embed(title=f"🏷️ Tags du site ({len(found)})", color=COLOR,
                              description=tags.overview(found)[:3000])
        if todo:
            embed.add_field(name=f"Posés par le bot, absents du site ({len(todo)})", value=todo_text[:1000],
                            inline=False)
        if changes:
            embed.add_field(name=f"Différents de config/themes.yaml ({len(changes)})", value=change_text[:1000],
                            inline=False)
        todo, changes = (todo if creer else []), (changes if harmoniser else [])
        if not todo and not changes:
            embed.set_footer(text="/profil tags creer:True crée ceux qui manquent, harmoniser:True applique l'émoji et "
                                  "la couleur du fichier. Un tag absent du fichier n'est jamais touché.")
            await interaction.edit_original_response(embed=embed)
            return
        embed = discord.Embed(title="🏷️ Modifier les tags du site ?", color=COLOR, description=(
            (f"**Créer ({len(todo)})**\n{todo_text[:1500]}\n\n" if todo else "")
            + (f"**Harmoniser ({len(changes)})**\n{change_text[:2000]}" if changes else "")))
        if not s.is_live("tag_card"):
            embed.description = "ℹ️ Écritures simulées (DRY_RUN / SIMULATE) : rien ne sera modifié.\n\n" + embed.description
        view = Confirm(s.discord_owner_id)
        await interaction.edit_original_response(embed=embed, view=view)
        await view.wait()
        if not view.value:
            embed.title, embed.color = "Aucun tag modifié", GREY
            await interaction.edit_original_response(embed=embed, view=None)
            return
        done, errors = [], []
        for tag in todo:
            try:
                ok, why = await tags.create(ctx, tag)
            except ApiError as exc:
                ok, why = False, str(exc)
            (done if ok else errors).append(f"créé : {tag.label}" if ok else f"{tag.label} : {why}")
        for change in changes:
            try:
                ok, why = await tags.restyle(ctx, change)
            except ApiError as exc:
                ok, why = False, str(exc)
            (done if ok else errors).append(f"{change.name} `{change.color}`" if ok else f"{change.old_name} : {why}")
        log.info("Discord : %d tag(s) créé(s) ou harmonisé(s), %d refusé(s)", len(done), len(errors))
        embed = discord.Embed(title=f"🏷️ {len(done)} tag(s) modifié(s)", color=ORANGE if errors else GREEN,
                              description="\n".join(f"• {t}" for t in done)[:3000] or "Aucun.")
        if errors:
            embed.add_field(name="Refusés", value="\n".join(errors)[:1000], inline=False)
        await interaction.edit_original_response(embed=embed, view=None)

    async def snipe_choices(_interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return [app_commands.Choice(name=sn.label[:100], value=sn.title[:100])
                for sn in (await snipes.load(ctx.db)).values() if current.casefold() in sn.title.casefold()][:25]

    @G["sniper"].command(name="annuler", description="Ne plus demander une carte au sniper")
    @app_commands.describe(titre="carte demandée")
    @app_commands.autocomplete(titre=snipe_choices)
    async def annuler(interaction: discord.Interaction, titre: str) -> None:
        removed = await snipes.remove(ctx.db, titre)
        if sniper is not None:
            await sniper.reload_snipes()
        if not removed:
            await interaction.response.send_message(embed=discord.Embed(
                title="Rien à annuler", description=f"« {titre} » n'était pas demandée au sniper.", color=GREY))
            return
        await interaction.response.defer()
        embed = discord.Embed(title=f"🎯 Demande annulée : {removed.title}", color=GREY,
                              description=f"Le sniper ne la mise plus (il allait jusqu'à {wb(removed.max_price)} WB"
                                          + (f", {removed.rarity} seulement" if removed.rarity else "") + ").")
        from src.discord_cards import card_image  # même module chargé par build_client
        if image := await card_image(ctx, removed.title):
            embed.set_thumbnail(url=image)
        await followup(interaction, embed=embed)

    for group in G.values():
        tree.add_command(group)
    from src.discord_menu import register_menu
    register_menu(tree, G, COMMAND_GROUPS, s.discord_owner_id)

    return client


async def run_discord(ctx: Context, workers: list[Worker], cli: ModuleType, started_at: datetime) -> None:
    """Connecte le bot et répond aux commandes jusqu'à l'arrêt (relancé par `supervise` s'il tombe)."""
    async with build_client(ctx, workers, cli, started_at) as client:
        try:
            await client.start(ctx.settings.discord_bot_token)
        finally:
            ctx.notifier.with_buttons = None  # messages de nouveau par les webhooks seuls
            ctx.notifier.bot_edit = ctx.notifier.bot_delete = None
            if task := getattr(client, "watch_task", None):
                task.cancel()
