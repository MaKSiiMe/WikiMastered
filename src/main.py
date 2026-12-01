"""Point d'entrée : orchestre les workers et expose quelques commandes CLI.

    python -m src.main run                      # le bot (commande par défaut du conteneur)
    python -m src.main check                    # vérifie la session et affiche le solde
    python -m src.main inspect                  # capture et compare les vraies réponses JSON
    python -m src.main inventory scan|report|list|discard [--apply]
    python -m src.main report                   # envoie le bilan du jour sur Discord
    python -m src.main roi [--days 7]           # bénéfice et ROI des reventes, jour par jour
    python -m src.main prices "Titre"           # ventes observées d'une carte, estimation du bot (--shiny)
    python -m src.main collection               # collection à compléter (jours de l'année…)
    python -m src.main market [--pages 4] [--rarity UR]  # où sont les fins imminentes dans le marché
    python -m src.main profile                  # profil du joueur : solde, paquets, pity…
    python -m src.main hours [--rarity UR,L]    # à quelle heure de fin les enchères se vendent le mieux
    python -m src.main gifs                     # les cartes GIF se vendent-elles mieux ?
    python -m src.main sniper-report [--hours 24] [--summary] [--breakdown]  # enchères misées par le sniper
    python -m src.main sniper-backtest [--days 7] [--capital 20000]  # autres réglages rejoués sur les ventes vues
    python -m src.main reset-simulation [--apply]  # efface les mises et ventes simulées
    python -m src.main journal [--since 6h] [--ev stats,enchere] [--events]  # journal détaillé, en JSON
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import signal
import statistics as st
import sys
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta

import httpx

from src.account import bilan_text as account_bilan
from src.backup import backup_loop
from src.config import RARITY_RANK, Settings, get_settings
from src.core import journal, timeutils
from src.core.api import WikiMastersAPI
from src.core.client import LANE, WikiMastersClient
from src.core.database import Database
from src.core.endpoints import Endpoints
from src.core.models import MarketPage
from src.core.notifier import DiscordNotifier, Topic
from src.core.pricing import PriceService, Quote, advised_bid
from src.core.shared_prices import SharedPrices
from src.core.stats import network_lines, workers_line
from src.core.winmodel import thresholds_text
from src.core.timeutils import local_dt, next_local, now_local, set_timezone, sleep_until, utcnow
from src.overrides import load as load_overrides
from src.pauses import load as load_pauses
from src.recap import recap_loop
from src.roi import Roi, plural, roi, roi_text, wb
from src.sniper_backtest import cases_from
from src.sniper_backtest import render as backtest_text
from src.sniper_report import breakdown, sniper_report
from src.tools.inspect_api import inspect
from src.workers.account_value import AccountValue
from src.workers.achievements import AchievementsWorker
from src.workers.auction_sniper import AuctionSniper
from src.workers.base import Context, Worker
from src.workers.collection import CollectionWorker, progress_lines, summary_line, targets, unknown_text
from src.workers.themes import ThemeTagger
from src.workers.collection import refresh as refresh_collection
from src.workers.inventory_manager import InventoryManager
from src.workers.inventory_manager import cli as inventory_cli
from src.workers.profile_guard import ProfileGuard
from src.workers.shiny import ShinySales
from src.workers.trade_watch import TradeWatch
from src.workers.value_scan import ValueScan
from src.workers.wishes import WishWatch
from src.workers.favorites import FavoriteWatch
from src.workers.friend_watch import FriendWatch

log = logging.getLogger("wikimastered")


def setup_logging(settings: Settings, *, with_journal: bool) -> None:
    """Console pour toutes les commandes ; journal détaillé (src/core/journal.py) pour le bot seulement : une
    commande lancée à côté dans la console du conteneur n'écrit pas dans le fichier du bot."""
    journal.setup(settings.log_level, settings.data_dir / "logs" if with_journal else None,
                  settings.log_journal_keep_days)


stats_log = logging.getLogger("stats")


async def stats_loop(ctx: Context, workers: list[Worker]) -> None:
    """Toutes les LOG_STATS_MINUTES : passages de chaque worker et requêtes au site, quelques lignes en console et le
    détail dans le journal (événement « stats »). Le dernier relevé est montré par /bot etat."""
    since = utcnow()
    while True:
        await asyncio.sleep(ctx.settings.log_stats_minutes * 60)
        now = utcnow()
        seconds = (now - since).total_seconds()
        passes = {}
        for w in workers:
            passes[w.name] = {**w.passes.take(), **({"pause": True} if w.paused else {})}
            try:
                passes[w.name] |= w.stats()
            except Exception:  # noqa: BLE001 - le relevé des autres part quand même
                log.exception("stats de %s impossibles", w.name)
        net = ctx.client.net.take()
        stats_log.info("workers en %.0f min : %s", seconds / 60, workers_line(passes))
        for name, w in passes.items():
            if phases := w.get("etapes"):
                busy = sum(phases.values()) or 1
                stats_log.info("%s, temps par étape : %s", name,
                               " · ".join(f"{label} {spent / busy:.0%}" for label, spent in list(phases.items())[:6]))
        for line in network_lines(net, seconds):
            stats_log.info("réseau : %s", line)
        journal.event("stats", depuis=since.isoformat(), secondes=round(seconds), workers=passes, reseau=net)
        ctx.last_stats = {"at": now, "seconds": seconds, "workers": passes, "net": net}
        since = now


def print_journal(settings: Settings, since: str, kinds: str, events_only: bool) -> None:
    """Lignes du journal (JSON) sur la sortie, pour les analyser hors du conteneur."""
    start = datetime.now() - journal.parse_duration(since)
    wanted = {k.strip() for k in kinds.split(",") if k.strip()} or None
    for line in journal.read(settings.data_dir / "logs", start, wanted, events_only=events_only):
        print(line)


@contextlib.asynccontextmanager
async def build_context(settings: Settings):
    set_timezone(settings.timezone)
    notifier = DiscordNotifier(settings.discord_webhook_main, settings.discord_webhook_alerts,
                               settings.discord_mention, settings.dry_run, footer=f"Mode {settings.mode_label}",
                               activity_webhook_url=settings.discord_webhook_activity,
                               channel_webhooks={"sniper": settings.discord_webhook_sniper,
                                                 "ventes": settings.discord_webhook_resale,
                                                 "collection": settings.discord_webhook_collection,
                                                 "bilan": settings.discord_webhook_report,
                                                 "systeme": settings.discord_webhook_system,
                                                 "wikinsider": settings.discord_webhook_wikinsider})
    notifier.start()
    endpoints = Endpoints.load(settings.endpoints_file, settings.wm_base_url)
    client = WikiMastersClient(settings, endpoints, notifier)
    db = Database(settings.data_dir / "wikimastered.db")
    await db.connect()
    notifier.store = db  # messages uniques des positions
    shared = SharedPrices(settings.shared_prices_url, settings.shared_prices_token,
                          timedelta(minutes=settings.quote_cache_minutes))
    api = WikiMastersAPI(client, shared)
    ctx = Context(settings, client, api, db, notifier, PriceService(api, db, settings.quote_cache_minutes, settings.quote_recent_sales,
                                                                    settings.quote_site_margin_ratio))
    if settings.realtime_enabled:
        from src.core.realtime import Realtime  # websockets chargé seulement avec le temps réel

        ctx.realtime = Realtime(client)
    try:
        yield ctx
    finally:
        await shared.close()
        await client.close()
        await db.close()
        await notifier.close()


async def daily_report(ctx: Context, *, send: bool = True) -> dict:
    report = await daily_report_parts(ctx)
    if send:
        ctx.notifier.info(f"Bilan du {now_local():%d/%m}", report.description, topic=Topic.REPORT,
                          columns=report.columns, sections=report.sections)
    return report.stats


@dataclass
class Report:
    """Bilan du jour : la ligne du haut, les chiffres clés côte à côte, puis un bloc par activité."""

    stats: dict
    description: str
    columns: list[tuple[str, str]]
    sections: list[tuple[str, str]]


async def daily_report_parts(ctx: Context) -> Report:
    """Chiffres du jour, puis le bilan tel qu'envoyé le soir (aussi demandé par /compte bilan sur Discord)."""
    since = local_dt(now_local().date(), time(0, 0))
    stats = await ctx.db.report(since)
    try:
        stats["balance"] = await asyncio.wait_for(ctx.api.balance(), timeout=60)
    except Exception:  # noqa: BLE001 - le bilan part même sans solde
        stats["balance"] = "?"
    description, sections = report_sections(stats, live_bids=ctx.settings.is_live("place_bid"))
    if not ctx.settings.is_live("place_bid"):  # sniper simulé : on juge la simulation
        sections.append(as_section(validation_text(await ctx.db.validation_stats(since,
                                                                                 ctx.settings.quote_min_sales))))
    if ctx.settings.collection_sets or ctx.settings.collection_titles:
        sections.append((Topic.COLLECTION.value, summary_line(await ctx.db.kv_get("collection"), targets(ctx))))
    if text := calibration_text(await ctx.db.calibration(since)):
        sections.append(("📏 Estimations", text))
    columns: list[tuple[str, str]] = []
    try:
        value = await account_bilan(ctx, stats["balance"] if isinstance(stats["balance"], int) else None)
    except Exception:  # noqa: BLE001 - le bilan part sans la valeur du compte
        log.exception("Valeur du compte indisponible pour le bilan")
        value = None
    if value:
        description, columns = value
    return Report(stats, description, columns, sections)


def report_sections(stats: dict, *, live_bids: bool) -> tuple[str, list[tuple[str, str]]]:
    """Bilan du soir : le solde en tête, puis un bloc par activité de la journée, sans les compteurs à zéro."""
    balance = stats["balance"]
    description = f"Solde : **{wb(balance)} WB**" if isinstance(balance, int) else "Solde : inconnu"
    # Positions simulées et mises de collection réelles (SIMULATE=sniper) : les deux comptes, sinon les cartes
    # gagnées (toujours réelles) semblaient venir des mises simulées.
    rejected = stats.get("bids_rejected", 0)
    bought = [f"**{plural(stats['auctions_won'], 'achat')}** ({wb(stats['spent_won'])} WB)"
              if stats["auctions_won"] else "",
              f"{plural(stats.get('won_collection', 0), 'carte de collection', 'cartes de collection')} "
              f"({wb(stats.get('spent_collection', 0))} WB)" if stats.get("won_collection") else ""]
    bids = [plural(stats["bids_placed"], "mise placée", "mises placées")
            if live_bids or stats["bids_placed"] else "",
            plural(rejected, "refusée", "refusées") + " par le site" if rejected else "",
            plural(stats["bids_simulated"], "mise simulée", "mises simulées")
            if not live_bids or stats["bids_simulated"] else ""]
    buying = [" · ".join(b for b in bought if b), " · ".join(b for b in bids if b)]
    resale = [f"**{plural(stats['positions_sold'], 'revendue')}** · bénéfice **{wb(stats['profit'], True)} WB**"
              if stats["positions_sold"] else "",
              f"{plural(stats['positions_held'], 'position')} en stock · "
              f"{wb(stats['capital_in_positions'])} WB immobilisés"]
    if stats.get("positions_held_sim"):
        resale.append(f"{plural(stats['positions_held_sim'], 'simulée', 'simulées')} "
                      f"({wb(stats.get('capital_simulated', 0))} WB fictifs)")
    if stats["profit_simulated"]:
        resale.append(f"Bénéfice simulé : {wb(stats['profit_simulated'], True)} WB")
    extra = [f"{plural(stats['doublons_vendus'], 'doublon vendu', 'doublons vendus')} "
             f"({wb(stats['doublons_recette'])} WB)" if stats["doublons_vendus"] else "",
             plural(stats["discarded"], "carte défaussée", "cartes défaussées") if stats["discarded"] else ""]
    if any(extra):
        resale.append(" · ".join(x for x in extra if x))
    return description, [("🎯 Achats", "\n".join(x for x in buying if x)),
                         ("💰 Reventes", "\n".join(x for x in resale if x))]


CALIBRATION_MIN = 10  # enchères ou reventes du jour en dessous desquelles la médiane ne dit rien
CALIBRATION_LOW = 1.05  # enchères perdues finies au-dessus de l'estimation × N : estimations trop basses


def calibration_text(ratios: dict[str, list[float]]) -> str:
    """Bloc « Estimations » du bilan, seulement quand elles sont trop basses : les enchères perdues du jour ont fini
    au-dessus de l'estimation × CALIBRATION_LOW. Sinon vide : rien à faire. Les deux rapports vont dans les logs."""
    lost, sold = ratios.get("lost") or [], ratios.get("sold") or []
    if lost or sold:
        log.info("estimations du jour : enchères perdues ×%.2f (%d), reventes ×%.2f (%d)",
                 st.median(lost) if lost else 0, len(lost), st.median(sold) if sold else 0, len(sold))
    if len(lost) < CALIBRATION_MIN or (ratio := st.median(lost)) < CALIBRATION_LOW:
        return ""
    return (f"⚠️ Trop basses : les enchères perdues ont fini à ×{ratio:.2f} de l'estimation ({len(lost)}). "
            "Les prix montent, `QUOTE_SITE_MARGIN_RATIO` est à relever.").replace("×1.", "×1,")


def as_section(text: str) -> tuple[str, str]:
    """« **Titre** : texte » ou « **Titre**\ntexte » devient un bloc (titre, texte)."""
    if text.startswith("**"):
        head, _, rest = text[2:].partition("**")
        return head, rest.removeprefix(" :").strip() or "—"
    return "Divers", text


def validation_text(v: dict[str, int]) -> str:
    """Bloc « faut-il passer en réel ? » du bilan, pendant la simulation."""
    lines = [
        "**Validation de la simulation (depuis le début)**",
        f"Marché observé : {v['observed_today']} ventes aujourd'hui, {v['observed_total']} au total, "
        f"{v['cards_priced']} cartes cotables.",
        f"Positions : {v['sim_bought']} achetées, {v['sim_sold']} revendues ({v['sim_profit']:+d} WB), "
        f"{v['sim_kept']} gardées invendues ({v['sim_kept_cost']} WB immobilisés), {v['sim_held']} en cours.",
    ]
    if v["uncertain"]:
        lines.append(f"Écritures incertaines en attente : {v['uncertain']}.")
    if v["sim_sold"] + v["sim_kept"] < 10:
        lines.append("Pas encore assez de reventes simulées pour conclure (10 au moins).")
    elif v["sim_profit"] - v["sim_kept_cost"] > 0:
        lines.append("Bilan positif, même en comptant les invendues comme perdues : le passage en réel est "
                     "envisageable (DRY_RUN=false).")
    else:
        lines.append("Bilan négatif si on compte les invendues comme perdues : rester en simulation.")
    return "\n".join(lines)


async def report_loop(ctx: Context) -> None:
    """Bilan quotidien, puis entretien de la base. Une erreur n'arrête jamais le bot."""
    while True:
        await sleep_until(next_local(ctx.settings.report_daily_time))
        try:
            await daily_report(ctx)
        except Exception:  # noqa: BLE001 - le bot continue sans bilan
            log.exception("Bilan quotidien impossible")
        try:
            removed = await ctx.db.purge(utcnow())
            log.info("Entretien de la base : %s", ", ".join(f"{t} -{n}" for t, n in removed.items() if n) or "rien")
        except Exception:  # noqa: BLE001
            log.exception("Entretien de la base impossible")


async def sniper_report_loop(ctx: Context) -> None:
    """Chaque matin, le récap de toutes les enchères misées par le sniper sur les dernières heures."""
    while True:
        await sleep_until(next_local(ctx.settings.report_sniper_time))
        try:
            await send_sniper_report(ctx, ctx.settings.report_sniper_hours)
        except Exception:  # noqa: BLE001 - le bot continue sans ce récap
            log.exception("Récap du sniper impossible")


async def send_sniper_report(ctx: Context, hours: float, *, send: bool = True) -> str:
    until = utcnow()
    since = until - timedelta(hours=hours)
    if send:
        title, summary, sections = await sniper_report(ctx.db, since, until, ctx.settings.market_fee_ratio)
        ctx.notifier.info(title, summary, topic=Topic.SNIPER, sections=sections, important=True)
    title, summary, sections = await sniper_report(ctx.db, since, until, ctx.settings.market_fee_ratio, limit=None)
    return "\n\n".join([f"{title}\n{summary}", *(f"== {name} ==\n{body}" for name, body in sections)])


def bid_lift(sales) -> tuple[list[float], int]:
    """(prix final / prix de départ de chaque vente, nombre de ventes au prix de départ, sans surenchère)."""
    ratios = [s["price"] / s["base_amount"] for s in sales if s["base_amount"]]
    single = sum(1 for s in sales if s["base_amount"] and s["price"] <= s["base_amount"])
    return ratios, single


def gif_text(rows) -> str:
    """Les cartes à image animée (GIF) se vendent-elles mieux ? Par rareté : ventes, prix médian, prix final /
    prix de départ, part des ventes sans surenchère ; GIF contre images fixes, depuis le début du suivi."""
    groups: dict[tuple[str, bool], list] = {}
    for r in rows:
        groups.setdefault((r["rarity"], bool(r["is_gif"])), []).append(r)
    if not any(gif for _, gif in groups):
        return "Aucune vente de carte GIF observée pour l'instant (suivi depuis le déploiement)."
    lines = ["Ventes observées depuis le début du suivi des GIF (shiny exclues) :"]
    for rarity in sorted({r for r, _ in groups}, key=lambda r: -RARITY_RANK.get(r, -1)):
        for gif in (True, False):
            sales = groups.get((rarity, gif), [])
            if not sales:
                continue
            ratios, single = bid_lift(sales)
            cards = len({s["card_id"] for s in sales})
            lift = f", final/départ ×{st.median(ratios):.2f}, {single * 100 // max(1, len(ratios))} % sans " \
                   "surenchère" if ratios else ""
            lines.append(f"  {rarity:>2} {'GIF' if gif else 'img'} : {len(sales)} ventes ({cards} cartes), "
                         f"prix médian {st.median(s['price'] for s in sales):.0f}{lift}")
    return "\n".join(lines)


PROFILE_HIDDEN = ("email", "token", "secret", "password", "phone", "ip_address")  # jamais affichés, même collés ensuite


def profile_text(profile) -> str:
    """Réponse brute de `get_my_profile` (solde, paquets, régénération, pity…), une ligne par champ.
    Les champs personnels (e-mail, jetons…) sont masqués."""
    if not isinstance(profile, dict):
        return f"Réponse inattendue : {json.dumps(profile, ensure_ascii=False)[:300]}"
    lines = ["Profil lu sur le site (get_my_profile) :"]
    for key in sorted(profile):
        value = "***" if any(h in key.lower() for h in PROFILE_HIDDEN) else json.dumps(profile[key], ensure_ascii=False)
        lines.append(f"  {key} = {value[:200]}")
    return "\n".join(lines)


HOURS_MIN_SALES = 20  # en dessous, la médiane d'une heure ne dit rien : l'heure est marquée « ? »


def hours_text(rows, rarities: list[str]) -> str:
    """À quelle heure de fin (Paris) les enchères se vendent-elles le mieux ? Par rareté et par heure : ventes,
    prix médian, prix final / prix de départ, part des ventes sans surenchère."""
    if not rows:
        return "Aucune vente observée pour ces raretés."
    ends = [datetime.fromisoformat(r["ended_at"]).astimezone(timeutils.PARIS) for r in rows]
    lines = [f"Ventes observées du {min(ends):%d/%m %H:%M} au {max(ends):%d/%m %H:%M} (shiny et ventes suspectes "
             f"exclues), par heure de fin (Paris). Seules les enchères vendues sont vues : le volume dépend aussi de "
             f"l'offre, pas seulement de l'affluence. « ? » : moins de {HOURS_MIN_SALES} ventes."]
    for rarity in sorted(rarities, key=lambda r: -RARITY_RANK.get(r, -1)):
        sales = [(r, e) for r, e in zip(rows, ends, strict=True) if r["rarity"] == rarity]
        if not sales:
            continue
        lines.append(f"\n{rarity} : {len(sales)} ventes")
        lines.append("  heure   ventes   prix médian   final/départ   sans surenchère")
        for hour in range(24):
            here = [r for r, e in sales if e.hour == hour]
            if not here:
                continue
            ratios, single = bid_lift(here)
            ratio = f"×{st.median(ratios):.2f}" if ratios else "-"
            part = f"{single * 100 // len(ratios)} %" if ratios else "-"
            flag = " ?" if len(here) < HOURS_MIN_SALES else ""
            lines.append(f"  {hour:02d}h    {len(here):>6}   {st.median(r['price'] for r in here):>11.0f}   "
                         f"{ratio:>12}   {part:>15}{flag}")
    return "\n".join(lines)


PRICES_SHOWN = 15  # ventes observées affichées par rareté


def margin_text(site_margin: float) -> str:
    """Marge du plafond à côté de la cote du site (« 7707 WB × 1,1 ») ; rien sans marge."""
    return f" × {site_margin:g}".replace(".", ",") if site_margin != 1.0 else ""


def prices_text(title: str, observed, bought, selling, quotes: dict, site: dict, me: str | None, now: datetime,
                md: bool = False, resale: dict[tuple[str, bool], Quote] | None = None, fee: float = 0.0,
                shiny: bool = False, site_margin: float = 1.0) -> str:
    """Ventes observées d'une carte, estimation du bot, achats du bot et ventes en cours (commande prices).
    `md` : version Discord (/marche prix, voir prices_md). `resale` : revente estimée par
    (rareté, shiny) sur les ventes observées seules, d'où la mise conseillée pour l'acheter. `shiny` : les exemplaires
    shiny seuls (ventes, estimation, achats, ventes en cours), sans la cote du site qui ne les distingue pas. `site_margin` : marge du plafond
    (QUOTE_SITE_MARGIN_RATIO), montrée à côté de la cote."""
    def paris(value) -> str:
        moment = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        return f"{moment.astimezone(timeutils.PARIS):%d/%m %H:%M}"

    def bid_line(rarity: str, version: bool) -> str | None:
        """Mise conseillée : la plus petite dont la relance minimale (+10 %) atteint la revente (voir advised_bid)."""
        quote = (resale or {}).get((rarity, version))
        if quote is None or quote.average is None:
            return None
        bid, profit = advised_bid(quote.average, fee)
        # Shiny à côté de la carte normale : souvent peu de ventes, leur nombre est montré.
        kind = f"✨ shiny ({quote.count} vente(s))" if version and not shiny else "Pour revendre"
        if profit <= 0:
            return f"{kind} : revente ~{quote.average:.0f} WB, pas rentable"
        return (f"{kind} : miser {bid} WB au plus (revente ~{quote.average:.0f} WB, médiane des dernières ventes "
                f"sans la cote du site ; +{profit:.0f} WB)")

    observed = [r for r in observed if bool(r["is_shiny"]) == shiny]
    bought = [b for b in bought if bool(b["is_shiny"]) == shiny]
    selling = [a for a in selling if a.shiny == shiny]
    if md:
        return prices_md(observed, bought, selling, quotes, site, me, now, resale or {}, fee, shiny, site_margin)
    lines = [f"{title}{' ✨ shiny' if shiny else ''}",
             "Ventes observées par le bot : enchères finies avec au moins une mise, prix lu moins de 2 min avant la fin (une mise de dernière seconde peut manquer). Une vente sans mise n'est jamais "
             "comptée."]
    rarities = sorted({r["rarity"] for r in observed} | set(quotes), key=lambda r: -RARITY_RANK.get(r, -1))
    if not rarities:
        lines.append("  aucune")
    for rarity in rarities:
        sales = [r for r in observed if r["rarity"] == rarity]
        quote = quotes.get(rarity)
        estimate = f"~{quote.average:.0f} WB" if quote and quote.average is not None else "aucune"
        average = site.get(rarity, (None, None))[0]
        site_text = f"{average:.0f} WB{margin_text(site_margin)}" if average is not None else "inconnue"
        if shiny:
            lines.append(f"\n{rarity} ✨ : {len(sales)} vente(s) observée(s) · estimation du bot {estimate} (médiane des "
                         f"5 dernières ventes shiny, sans la moyenne du site)")
        else:
            lines.append(f"\n{rarity} : {len(sales)} vente(s) observée(s) · estimation du bot {estimate} (médiane des "
                         f"5 dernières, plafonnée par la moyenne du site : {site_text})")
        for version in ((True,) if shiny else (False, True)):
            if line := bid_line(rarity, version):
                lines.append("  " + line)
        for r in sales[:PRICES_SHOWN]:
            notes = []
            if r["base_amount"] and r["price"] <= r["base_amount"]:
                notes.append("au prix de départ, sans surenchère")
            if r["suspect"]:
                notes.append("suspecte, ignorée")
            start = f"départ {r['base_amount']}" if r["base_amount"] else "départ ?"
            notes_text = "  " + ", ".join(notes) if notes else ""
            lines.append(f"  {paris(r['ended_at'])}  {r['price']:>6} WB  ({start}){notes_text}")
        if len(sales) > PRICES_SHOWN:
            lines.append(f"  … et {len(sales) - PRICES_SHOWN} plus ancienne(s)")
    if bought:
        lines.append("\nAchats du bot :")
        for b in bought:
            kind = "simulé" if b["dry_run"] else "réel"
            sold = f", revendue {b['sale_price']}" if b["sale_price"] else ""
            ref = f"{b['reference_price']:.0f}" if b["reference_price"] else "?"
            lines.append(f"  {paris(b['placed_at'])}  {b['rarity']}  {kind} : {b['amount']} WB, estimée ~{ref}{sold}")
    heading = f"En vente maintenant ({len(selling)})" if selling else "En vente maintenant : aucune"
    lines.append(f"\n{heading}" + (" :" if selling else ""))
    for a in sorted(selling, key=lambda a: a.min_bid):
        price = f"mise actuelle {a.current_bid}" if a.current_bid else f"départ {a.base_amount}, aucune mise"
        mine = "  (toi)" if me and (a.seller_id or "").lower() == me.lower() else ""
        left = int(a.seconds_left(now) // 60)
        lines.append(f"  {a.rarity or '?':<3}{' ✨' if a.shiny else ''} {price}, fin dans {left // 60} h "
                     f"{left % 60:02d}{mine}")
    return "\n".join(lines)


PRICES_MD_SHOWN = 10  # ventes listées par rareté sur Discord (/marche prix)
PRICES_FOOTER = ("Ventes finies avec au moins une mise, vues par le bot (une mise de dernière seconde peut manquer). "
                 "Revente : médiane des dernières ventes, sans la cote du site.")


def prices_md(observed, bought, selling, quotes: dict, site: dict, me: str | None, now: datetime,
              resale: dict[tuple[str, bool], Quote], fee: float, shiny: bool, site_margin: float = 1.0) -> str:
    """/marche prix : par rareté, l'estimation et la mise conseillée en tête, puis les dernières ventes ; ensuite les achats
    du bot et les ventes en cours. Ce qui explique les chiffres est dans le pied du message (PRICES_FOOTER)."""
    def when(value) -> str:
        moment = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        return f"`{moment.astimezone(timeutils.PARIS):%d/%m %H:%M}`"

    def bid_line(rarity: str, version: bool) -> str | None:
        quote = resale.get((rarity, version))
        if quote is None or quote.average is None:
            return None
        bid, profit = advised_bid(quote.average, fee)
        kind = f"✨ Shiny ({plural(quote.count or 0, 'vente')})" if version and not shiny else "🎯 Pour revendre"
        if profit <= 0:
            return f"{kind} : revente ~{wb(quote.average)} WB, pas rentable"
        return f"{kind} : miser **{wb(bid)} WB** au plus · revente ~{wb(quote.average)} WB ({wb(profit, True)})"

    lines = ["✨ **Shiny seulement.**"] if shiny else []
    rarities = sorted({r["rarity"] for r in observed} | set(quotes), key=lambda r: -RARITY_RANK.get(r, -1))
    if not rarities:
        lines.append("Aucune vente observée.")
    for rarity in rarities:
        sales = [r for r in observed if r["rarity"] == rarity]
        quote = quotes.get(rarity)
        estimate = f"**~{wb(quote.average)} WB**" if quote and quote.average is not None else "aucune"
        average = site.get(rarity, (None, None))[0]
        how = "médiane des 5 dernières ventes shiny" if shiny else \
            "médiane des 5 dernières, plafonnée par la cote du site" + \
            (f" ({wb(average)} WB{margin_text(site_margin)})" if average is not None else " (inconnue)")
        lines += ["" if lines else None, f"**{rarity}**{' ✨' if shiny else ''} · {plural(len(sales), 'vente')} · "
                  f"estimation {estimate}", f"*{how}*"]
        lines += [line for version in ((True,) if shiny else (False, True)) if (line := bid_line(rarity, version))]
        for r in sales[:PRICES_MD_SHOWN]:
            notes = [f"départ {wb(r['base_amount'])}" if r["base_amount"] else "départ ?"]
            if r["base_amount"] and r["price"] <= r["base_amount"]:
                notes.append("sans surenchère")
            if r["suspect"]:
                notes.append("⚠️ suspecte, ignorée")
            lines.append(f"{when(r['ended_at'])} **{wb(r['price'])} WB** · {' · '.join(notes)}")
        if len(sales) > PRICES_MD_SHOWN:
            lines.append(f"… et {plural(len(sales) - PRICES_MD_SHOWN, 'plus ancienne', 'plus anciennes')}")
    if bought:
        lines += ["", "**Achats du bot**"]
        for b in bought:
            sold = f" · revendue {wb(b['sale_price'])} WB" if b["sale_price"] else ""
            ref = f" (estimée ~{wb(b['reference_price'])})" if b["reference_price"] else ""
            sim = " *(simulé)*" if b["dry_run"] else ""
            lines.append(f"{when(b['placed_at'])} {b['rarity']} · {wb(b['amount'])} WB{ref}{sold}{sim}")
    lines += ["", f"**En vente maintenant ({len(selling)})**" if selling else "**En vente maintenant** : aucune"]
    for a in sorted(selling, key=lambda a: a.min_bid):
        left = int(a.seconds_left(now) // 60)
        amount = f"**{wb(a.current_bid)} WB** (mise)" if a.current_bid else \
            f"**{wb(a.base_amount)} WB** (départ, aucune mise)"
        mine = " · toi" if me and (a.seller_id or "").lower() == me.lower() else ""
        lines.append(f"`fin dans {left // 60} h {left % 60:02d}` {a.rarity or '?'}{' ✨' if a.shiny else ''} · "
                     f"{amount}{mine}")
    return "\n".join(line for line in lines if line is not None)


async def prices_status(ctx: Context, title: str, md: bool = False, shiny: bool = False) -> str:
    observed = await ctx.db.observed_for_title(title)
    auctions, _ = await ctx.api.market_page(sort="ending_soon", q=title, limit=50)
    now = utcnow()
    selling = [a for a in auctions if a.title.casefold() == title.casefold() and a.seconds_left(now) > 0]
    card_ids = {r["card_id"] for r in observed} | {a.catalog_id for a in selling}
    if not card_ids:
        return f"« {title} » : ni vente observée ni vente en cours (titre exact de la carte, sans « (L) »)."
    quotes, site, resale = {}, {}, {}
    for card_id in card_ids:  # en principe une seule carte par titre
        quotes.update({r: q for r, q in (await ctx.prices.quotes(card_id, shiny=shiny)).items() if r in RARITY_RANK})
        cached = await ctx.db.price_get(card_id)
        site.update(cached[1] if cached else {})
        for version in (False, True):
            resale.update({(r, version): q for r, q in (await ctx.prices.observed_quote(card_id, version)).items()})
    name = selling[0].title if selling else title
    return prices_text(name, observed, await ctx.db.bids_for_title(title), selling, quotes, site,
                       ctx.client.user_id, now, md, resale, ctx.settings.market_fee_ratio, shiny, ctx.prices.site_margin)


async def roi_report(ctx: Context, days: int) -> Roi:
    today = now_local().date()
    rows = await ctx.db.position_results(local_dt(today - timedelta(days=days - 1), time(0, 0)))
    held = await ctx.db.positions_summary()
    return roi(rows, days, today, ctx.settings.market_fee_ratio, (held["real_count"], held["real_cost"]))


async def roi_status(ctx: Context, days: int) -> str:
    return roi_text(await roi_report(ctx, days))


async def heartbeat(ctx: Context) -> None:
    path = ctx.settings.data_dir / "heartbeat"
    while True:
        # Dans un thread : sur un disque qui cale, l'écriture figeait toute la boucle, donc tous les workers et
        # Discord (le 18/11 chez un ami : « heartbeat blocked for more than 10 seconds »).
        await asyncio.to_thread(path.write_text, now_local().isoformat(), encoding="utf-8")
        ctx.client.check_cookie_drop()
        await asyncio.sleep(30)


KUMA_PUSH_SECONDS = 60


async def kuma_push(http: httpx.AsyncClient, url: str, worker: Worker) -> bool:
    """Signale à Uptime Kuma le dernier passage réussi. Un échec n'est qu'un avertissement : Kuma, sans nouvelle,
    préviendra de lui-même."""
    try:
        resp = await http.get(url.split("?", 1)[0], params={
            "status": "up", "msg": "OK", "ping": round(worker.last_duration * 1000)})
        resp.raise_for_status()
        return True
    except Exception as exc:  # noqa: BLE001 - le moniteur ne doit jamais gêner le bot
        log.warning("Uptime Kuma injoignable : %s", f"{type(exc).__name__} {exc}"[:200])
        return False


async def kuma_loop(ctx: Context, workers: list[Worker]) -> None:
    """Toutes les minutes, si un worker a fini un passage depuis le dernier appel, prévient Uptime Kuma (le plus
    récent, avec sa durée)."""
    last_sent = None
    async with httpx.AsyncClient(timeout=10) as http:
        while True:
            await asyncio.sleep(KUMA_PUSH_SECONDS)
            done = [w for w in workers if w.last_ok is not None]
            if not done:
                continue
            latest = max(done, key=lambda w: w.last_ok)
            if latest.last_ok != last_sent and await kuma_push(http, ctx.settings.kuma_push_url, latest):
                last_sent = latest.last_ok


SUPERVISE_BASE_SECONDS = 30  # 1re relance d'une tâche arrêtée, doublée à chaque nouvel arrêt (10 min au plus)


async def supervise(name: str, start: Callable[[], Awaitable[None]], notifier) -> None:
    """Fait tourner une tâche et la relance si elle s'arrête : un worker en panne ne coupe jamais les autres.
    Ses requêtes au site sont comptées sous son nom, et suivent son écart HTTP_WORKER_SPACING_SECONDS."""
    LANE.set(name)
    failures = 0
    while True:
        started = asyncio.get_running_loop().time()
        try:
            await start()
            reason = "terminée sans raison"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - la tâche est relancée, les autres continuent
            log.exception("La tâche %s s'est arrêtée", name)
            reason = f"{type(exc).__name__} : {exc}"[:300]
        failures = 1 if asyncio.get_running_loop().time() - started > 3600 else failures + 1  # relance rapide après 1 h stable
        delay = min(600, SUPERVISE_BASE_SECONDS * 2 ** (failures - 1))
        log.error("tâche %s relancée dans %d s (%s)", name, delay, reason)
        if failures in (1, 5):
            notifier.critical(f"{name} : tâche arrêtée, relancée", f"{reason}\nLes autres workers continuent. "
                              f"Nouvel essai dans {delay} s.")
        await asyncio.sleep(delay)


async def run_bot(settings: Settings) -> None:
    async with build_context(settings) as ctx:
        await ctx.client.discover_anon_key()
        await load_pauses(ctx)
        if changed := await load_overrides(ctx):
            log.info("Réglages changés sur Discord : %s", ", ".join(f"{k}={v}" for k, v in changed.items()))
        workers: list[Worker] = []
        if settings.sniper_enabled:
            workers.append(AuctionSniper(ctx))
        if settings.inventory_enabled:
            workers.append(InventoryManager(ctx))
        if settings.collection_sets or settings.collection_titles:
            workers.append(CollectionWorker(ctx))
        if settings.themes_enabled:
            workers.append(ThemeTagger(ctx))
        if settings.achievements_enabled:
            workers.append(AchievementsWorker(ctx))
        if settings.value_scan_enabled:
            workers.append(ValueScan(ctx))
        if settings.account_value_enabled:
            workers.append(AccountValue(ctx))
        if settings.trades_enabled:
            workers.append(TradeWatch(ctx))
        if settings.sniper_enabled and settings.wish_max_price > 0:
            workers.append(WishWatch(ctx))
        if settings.sniper_enabled and settings.favorites_upgrade:
            workers.append(FavoriteWatch(ctx))
        if settings.friends_check_hours > 0:
            workers.append(FriendWatch(ctx))
        if settings.sniper_enabled and ctx.api.shared and ctx.api.shared.enabled:
            workers.append(ShinySales(ctx))
        if settings.guard_enabled and settings.supabase_anon_key:
            workers.insert(0, ProfileGuard(ctx))  # en premier : une sanction arrête le bot avant les autres
        elif settings.guard_enabled:
            ctx.notifier.warning("Garde des sanctions inactive", "Clé publique introuvable sur le site et "
                                 "SUPABASE_ANON_KEY vide : le profil ne peut pas être lu, une sanction du site "
                                 "n'arrêterait pas le bot.")
        if ctx.client.halted:
            ctx.notifier.critical("Bot à l'arrêt", f"{ctx.client.halted}\nAucune requête ne part. Pour reprendre : "
                                  "`rm data/HALT` dans la console du conteneur, puis redémarre la stack.")

        mode = settings.mode_label
        names = ", ".join(w.name for w in workers) or "aucun"
        log.info("Démarrage en mode %s — workers : %s — joueur %s", mode, names, ctx.client.user_id or "?")
        ctx.notifier.info("Bot démarré", f"Mode {mode}\nWorkers : {names}\nSession : {ctx.client.session_status()}",
                          important=True)
        if legacy := settings.legacy_names:
            lines = "\n".join(f"{old} → {new}" for old, new in legacy)
            log.warning("Réglages sous leur ancien nom (encore lus, à renommer) : %s",
                        ", ".join(f"{old} → {new}" for old, new in legacy))
            ctx.notifier.warning(f"{len(legacy)} réglage(s) sous leur ancien nom",
                                 f"Encore lus, mais à renommer dans Portainer (ou le .env) :\n{lines}"[:3900])
        if unused := settings.unused_names:
            log.warning("Variables que le bot ne lit pas (à retirer de Portainer ou du .env) : %s", ", ".join(unused))
            ctx.notifier.warning(f"{len(unused)} variable(s) que le bot ne lit pas",
                                 "Réglage retiré du bot, ou nom mal écrit : sans effet, à retirer de Portainer (ou du "
                                 f".env), ou à corriger si c'est une faute de frappe :\n{chr(10).join(unused)}"[:3900])
        if same := settings.default_names:
            log.info("Réglages égaux au défaut du dépôt (%d, sans effet aujourd'hui mais gardés si le défaut change) : "
                     "%s", len(same), ", ".join(same))

        # Chaque tâche est supervisée à part : si l'une plante, elle est relancée et les autres continuent.
        started_at = utcnow()
        jobs: list[tuple[str, Callable[[], Awaitable[None]]]] = [(w.name, w.run) for w in workers]
        jobs += [("report", lambda: report_loop(ctx)), ("heartbeat", lambda: heartbeat(ctx))]
        if settings.report_recap_hours > 0:
            jobs.append(("recap", lambda: recap_loop(ctx, workers, started_at)))
        if settings.log_stats_minutes > 0:
            jobs.append(("stats", lambda: stats_loop(ctx, workers)))
        if settings.kuma_push_url:
            jobs.append(("kuma", lambda: kuma_loop(ctx, workers)))
        if ctx.realtime is not None:
            jobs.append(("temps-reel", ctx.realtime.run))
        if settings.sniper_enabled and settings.report_sniper_hours > 0:
            jobs.append(("sniper-report", lambda: sniper_report_loop(ctx)))
        if (settings.backup_enabled and settings.backup_keep_count > 0) or settings.quote_observed_keep_days > 0:
            jobs.append(("sauvegarde", lambda: backup_loop(ctx)))
        if settings.discord_bot_token and settings.discord_owner_id <= 0:
            ctx.notifier.warning("Commandes Discord inactives", "DISCORD_OWNER_ID manquant ou pas un nombre : il faut "
                                 "ton identifiant utilisateur (Mode développeur, clic droit sur ton pseudo > Copier "
                                 "l'identifiant utilisateur), pas ton pseudo.")
        elif settings.discord_bot_token:
            if settings.discord_guild_id < 0:
                ctx.notifier.warning("DISCORD_GUILD_ID ignoré", "Pas un nombre (clic droit sur le serveur > Copier "
                                     "l'identifiant du serveur) : commandes globales, jusqu'à 1 h pour apparaître.")
            from src.discord_bot import run_discord  # discord.py chargé seulement avec un bot configuré

            jobs.append(("discord", lambda: run_discord(ctx, workers, sys.modules[__name__], started_at)))
        tasks = [asyncio.create_task(supervise(name, start, ctx.notifier), name=name) for name, start in jobs]
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, stop.set)

        await stop.wait()
        log.info("Arrêt en cours…")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        ctx.notifier.warning("Bot arrêté", alert=False)  # à chaque redéploiement : rien à faire


async def reset_simulation(settings: Settings, apply: bool) -> None:
    """Repart d'une simulation propre : les réelles, les ventes observées et le reste sont gardés."""
    db = Database(settings.data_dir / "wikimastered.db")
    await db.connect()
    try:
        counts = await db.reset_simulation(apply=apply)
    finally:
        await db.close()
    what = f"{counts['mises']} mise(s) simulée(s) et {counts['ventes']} vente(s) simulée(s)"
    if apply:
        print(f"Effacé : {what}. Le bilan repart de zéro pour la validation de la simulation.")
    else:
        print(f"À effacer : {what}. Relance avec --apply pour les effacer (les données réelles sont gardées).")


async def sniper_backtest(settings: Settings, days: float, capital: int, resale: float, rarity: str) -> None:
    """Réglages du sniper rejoués sur les ventes observées : base seule, aucune requête au site."""
    db = Database(settings.data_dir / "wikimastered.db")
    await db.connect()
    try:
        since = utcnow() - timedelta(days=days)
        cases = cases_from(await db.backtest_sales(rarity), await db.site_average_history(rarity), since, settings)
        actual = await db.position_bids_outcome(since, rarity)
    finally:
        await db.close()
    budget = int(capital * settings.resale_capital_ratio / max(1, settings.resale_slots))
    print(backtest_text(cases, actual, settings, budget, days, resale))


async def sniper_value(settings: Settings, days: float) -> None:
    """Seuils de SNIPER_MIN_BID_VALUE rejoués sur les mises réelles : base seule, aucune requête au site."""
    db = Database(settings.data_dir / "wikimastered.db")
    await db.connect()
    try:
        rows = await db.bid_outcomes(utcnow() - timedelta(days=days))
    finally:
        await db.close()
    print(thresholds_text(rows, days, settings.market_fee_ratio))


async def collection_status(ctx: Context) -> None:
    """Relit la collection à compléter et affiche possédées / manquantes."""
    s = ctx.settings
    if not (s.collection_sets or s.collection_titles):
        print("Aucune collection configurée : ajoute COLLECTION_SETS=days (et COLLECTION_MAX_PRICE).")
        return
    print(f"COLLECTION_SETS = {s.collection_sets}  COLLECTION_TITLES = {s.collection_titles}")
    state = await refresh_collection(ctx)
    if state["unknown_sets"]:
        print(unknown_text(s, state["unknown_sets"]))
    by_key = targets(ctx)
    print("\n".join(progress_lines(state, by_key, utcnow(), days=30)))
    print("Manquantes : " + (", ".join(by_key.get(k, k) for k in state["missing"]) or "aucune"))
    if state["unmatched"]:
        print("Titres trouvés mais non reconnus (format différent ?) : " + ", ".join(state["unmatched"]))
    print(f"Mise maximale par carte manquante : {s.collection_max_price} WB")
    for name, cap in s.collection_set_max_price.items():
        print(f"  {name} : {cap:g} WB au plus")
    for name, ratio in s.collection_set_quote_ratio.items():
        print(f"  {name} : jusqu'à sa cote × {ratio:g}")
    if state.get("tag"):
        live = "" if s.is_live("tag_card") else " (simulé : DRY_RUN)"
        print(f"Étiquette « {state['tag']} » : {state['tagged']} ajoutée(s){live}, {state['to_tag']} restante(s)")
    if state.get("tag_error"):
        print(f"Étiquettes : {state['tag_error']}")


async def themes_status(ctx: Context) -> None:
    """Classe toute la collection par thème (Wikidata) et montre ce que le worker étiquettes poserait, sans rien
    écrire. Les faits lus sur Wikidata sont gardés en base, comme par le worker."""
    from src.core.wikidata import Wikidata
    from src.workers import themes

    wikidata = Wikidata()
    try:
        state = await themes.run_pass(ctx, wikidata, write=False)
    finally:
        await wikidata.close()
    print(themes.summary(state))
    if state["untagged"]:
        print("Sans thème (corrections possibles dans config/themes.yaml) : " + ", ".join(state["untagged"]))
    print(f"À poser : {state['to_add']} ; « {ctx.settings.tag_duplicate} » à retirer : {state['to_remove']}")
    if state["missing_tags"]:
        print("Étiquettes à créer sur le site : " + ", ".join(state["missing_tags"]))
    print("Champ « category » des cartes : " + ", ".join(f"{k} ({n})" for k, n in state["categories"].items()))


async def market_status(ctx: Context, pages: int, sort: str, rarity: str) -> None:
    """Lit quelques pages du marché (50 enchères, 3 s d'écart) et montre où sont les fins imminentes,
    avec les en-têtes de cache de la réponse (une réponse en cache peut dater de plusieurs secondes)."""
    await ctx.client._maybe_refresh()
    for page in range(1, pages + 1):
        if page > 1:
            await asyncio.sleep(3)
        resp = await ctx.client._send(ctx.client.endpoints.build("market_page", page=page, sort=sort, rarity=rarity))
        now = utcnow()
        cache = {k: v for k, v in resp.headers.items()
                 if k.lower() in ("age", "cache-control", "date", "etag", "last-modified", "expires")
                 or "cache" in k.lower()}
        if resp.status_code != 200:
            print(f"page {page} : HTTP {resp.status_code} {resp.text[:200]}")
            break
        result = MarketPage.model_validate(resp.json())
        auctions, more = result.items(), result.hasMore
        print(f"page {page} : en-têtes {cache}")
        left = sorted(a.seconds_left(now) for a in auctions)
        statuses = dict(Counter(a.status for a in auctions))
        span = f"fins de {left[0]:+.0f} s à {left[-1]:+.0f} s" if left else "vide"
        print(f"page {page} : {len(auctions)} enchères, {sum(x <= 0 for x in left)} terminées, "
              f"{sum(0 < x <= 60 for x in left)} finissent dans la minute, {span}, statuts {statuses}, "
              f"hasMore={more}")
        for a in auctions[:3] + auctions[-2:]:
            print(f"    {a.seconds_left(now):+8.0f} s  {a.status:<8} {a.rarity or '?':<3} {a.title[:50]}")
        if not more:
            break


async def check_session(ctx: Context) -> str:
    balance = await asyncio.wait_for(ctx.api.balance(), timeout=120)
    stats = await ctx.api.collection_stats()
    return (f"Session OK — joueur {ctx.client.user_id or '?'} — solde {balance} WB — {stats.total} exemplaires\n"
            f"Session : {ctx.client.session_status()}")


async def profile_status(ctx: Context) -> str:
    status, data = await ctx.client.supabase("POST", "rpc/get_my_profile", json_body={})
    return profile_text(data) if status == 200 else f"HTTP {status} : {profile_text(data)}"


async def gifs_status(ctx: Context) -> str:
    return gif_text(await ctx.db.gif_stats())


async def hours_status(ctx: Context, rarity: str) -> str:
    rarities = [r.strip().upper() for r in rarity.split(",") if r.strip()]
    return hours_text(await ctx.db.hour_stats(rarities), rarities)


async def sniper_report_status(ctx: Context, hours: float, summary: bool, with_breakdown: bool = False) -> str:
    text = await send_sniper_report(ctx, hours, send=False)
    text = text.split("\n\n== ", 1)[0] if summary else text
    if with_breakdown:
        rows = await ctx.db.bids_since(utcnow() - timedelta(hours=hours))
        text += "\n\n" + breakdown(rows, ctx.settings.market_fee_ratio)
    return text


def in_context(settings: Settings, command: Callable[[Context], Awaitable[object]]) -> None:
    """Exécute une commande avec le client, la base et Discord ; affiche son résultat, s'il y en a un."""
    async def _run() -> None:
        async with build_context(settings) as ctx:
            result = await command(ctx)
            if result is not None:
                print(result)
    asyncio.run(_run())


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="wikimastered")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("run", help="lance le bot")
    sub.add_parser("check", help="vérifie la session")
    sub.add_parser("report", help="envoie le bilan du jour")
    ins = sub.add_parser("inspect", help="capture les vraies réponses JSON (lecture seule)")
    ins.add_argument("--out", default=None)
    sub.add_parser("collection", help="collection à compléter : possédées / manquantes (lecture seule)")
    sub.add_parser("themes", aliases=["etiquettes"],
                   help="thèmes de toute la collection (Wikidata) et tags à poser (sans écrire)")
    mk = sub.add_parser("market", help="où sont les fins imminentes dans le marché (lecture seule)")
    mk.add_argument("--pages", type=int, default=4)
    mk.add_argument("--sort", default="ending_soon")
    mk.add_argument("--rarity", default="", help="C, PC, R, SR, UR, L…")
    sim = sub.add_parser("reset-simulation", help="efface les mises et ventes simulées (sans --apply : compte)")
    sim.add_argument("--apply", action="store_true", help="efface vraiment")
    sub.add_parser("gifs", help="les cartes GIF se vendent-elles mieux ? (ventes observées, lecture seule)")
    sub.add_parser("profile", help="profil du joueur lu sur le site : solde, paquets, pity… (lecture seule)")
    hr = sub.add_parser("hours", help="à quelle heure de fin les enchères se vendent-elles le mieux ? (lecture seule)")
    hr.add_argument("--rarity", default="UR,L", help="raretés séparées par des virgules (défaut UR,L)")
    snr = sub.add_parser("sniper-report", help="toutes les enchères misées sur les N dernières heures (lecture seule)")
    snr.add_argument("--hours", type=float, default=24)
    snr.add_argument("--summary", action="store_true", help="les chiffres seulement, sans la liste des enchères")
    snr.add_argument("--breakdown", action="store_true",
                     help="taux de victoire des positions par critère (enchère déjà disputée, mise / estimation…)")
    bt = sub.add_parser("sniper-backtest", help="autres réglages du sniper rejoués sur les ventes observées "
                                                "(lecture seule, sans requête au site)")
    bt.add_argument("--days", type=float, default=7)
    bt.add_argument("--capital", type=int, default=20000, help="WikiBidous + positions (budget d'une position)")
    bt.add_argument("--resale", type=float, default=1.0, help="revente = estimation × ce facteur (défaut 1)")
    bt.add_argument("--rarity", default="L")
    sv = sub.add_parser("sniper-value", help="ce que rapporte une mise selon sa valeur, et le seuil "
                                             "SNIPER_MIN_BID_VALUE à choisir (lecture seule, sans requête au site)")
    sv.add_argument("--days", type=float, default=7)
    jr = sub.add_parser("journal", help="lignes JSON du journal détaillé (data/logs/journal.jsonl), lecture seule")
    jr.add_argument("--since", default="6h", help="période : 90m, 6h, 2j (défaut 6h)")
    jr.add_argument("--ev", default="", help="seulement ces événements : stats,enchere…")
    jr.add_argument("--events", action="store_true", help="tous les événements, sans les logs")
    roi = sub.add_parser("roi", help="bénéfice et ROI des reventes du sniper, jour par jour (lecture seule)")
    roi.add_argument("--days", type=int, default=7)
    pr = sub.add_parser("prices", help="ventes observées d'une carte, estimation du bot et ventes en cours "
                                       "(lecture seule)")
    pr.add_argument("title", help="titre exact de la carte, entre guillemets")
    pr.add_argument("--shiny", action="store_true", help="exemplaires shiny seulement")
    inv = sub.add_parser("inventory", help="analyse / vente / défausse")
    inv.add_argument("action", choices=["scan", "report", "list", "discard"])
    inv.add_argument("--apply", action="store_true", help="exécute (simulé si DRY_RUN=true)")
    inv.add_argument("--lookups", type=int, default=None,
                     help="report : cotes demandées au site (route limitée ; défaut DUPLICATES_QUOTES_PER_RUN)")
    args = parser.parse_args(argv)

    settings = get_settings()
    command = args.command or "run"
    setup_logging(settings, with_journal=command == "run")
    if command == "journal":  # fichiers seuls : ni base ni requête au site
        print_journal(settings, args.since, args.ev, args.events)
        return
    if command == "run":
        asyncio.run(run_bot(settings))
        return
    if command == "reset-simulation":  # base seule : aucune requête au site
        asyncio.run(reset_simulation(settings, args.apply))
        return
    if command == "sniper-backtest":  # base seule : aucune requête au site
        asyncio.run(sniper_backtest(settings, args.days, args.capital, args.resale, args.rarity.upper()))
        return
    if command == "sniper-value":  # base seule : aucune requête au site
        asyncio.run(sniper_value(settings, max(0.5, args.days)))
        return
    commands: dict[str, Callable[[Context], Awaitable[object]]] = {
        "check": check_session,
        "report": daily_report,
        "inspect": lambda ctx: inspect(ctx, args.out),
        "collection": collection_status,
        "themes": themes_status,
        "etiquettes": themes_status,  # ancien nom, encore accepté
        "market": lambda ctx: market_status(ctx, max(1, min(args.pages, 10)), args.sort, args.rarity.upper()),
        "gifs": gifs_status,
        "profile": profile_status,
        "hours": lambda ctx: hours_status(ctx, args.rarity),
        "sniper-report": lambda ctx: sniper_report_status(ctx, args.hours, args.summary, args.breakdown),
        "prices": lambda ctx: prices_status(ctx, args.title, shiny=args.shiny),
        "roi": lambda ctx: roi_status(ctx, max(1, args.days)),
        "inventory": lambda ctx: inventory_cli(ctx, args.action, args.apply, args.lookups),
    }
    in_context(settings, commands[command])


if __name__ == "__main__":
    main()
