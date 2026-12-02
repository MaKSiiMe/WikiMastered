"""Cartes demandées sur Discord (/sniper demander) : le sniper les mise comme une carte de collection manquante.

Chaque demande = un titre exact, une mise maximale et, au choix, une rareté et « shiny seulement » (kv « snipes »).
Le sniper cherche la carte par son titre (comme un jour manquant), la relit en priorité dans sa fenêtre de mise et
mise le minimum, jusqu'à la mise maximale. Une carte gagnée est gardée (pas revendue) et la demande est
retirée ; /sniper annuler la retire avant.

Plusieurs exemplaires (`quantity`, 0 = tous) : la demande reste jusqu'au nombre voulu ou au budget total dépensé,
une vente à la fois ; la carte est aussi gardée (src/keeps.py) pour que les doublons ne soient ni vendus ni défaussés.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace

from src import keeps
from src.config import RARITY_RANK
from src.core.database import Database
from src.core.models import Auction
from src.core.timeutils import utcnow
from src.workers.collection import collection_key

KV_KEY = "snipes"
# Motif des mises d'une carte demandée : « collection » en tête, la carte est gardée comme une carte de collection.
REASON = "collection : demandée sur Discord"


@dataclass(frozen=True)
class Snipe:
    title: str
    max_price: int
    rarity: str = ""  # "" = toutes raretés
    added_at: str = ""
    shiny: bool = False  # shiny seulement (sinon shiny ou non : un shiny vaut ~6 fois la carte normale en L)
    # Carte souhaitée (src/workers/wishes.py), jamais gardée dans le kv « snipes » : `max_price` est WISH_MAX_PRICE,
    # la cote de la carte le baisse à chaque vente ; `above` : rang de la plus haute rareté déjà possédée.
    wish: bool = False
    above: int = -1
    # Carte favorite à monter en rareté (src/workers/favorites.py), jamais gardée non plus : plafond = sa cote seule
    # (`max_price` 0), jamais une vente shiny ; `above` comme pour une carte souhaitée.
    favorite: bool = False
    quantity: int = 1  # exemplaires voulus (0 : tous, jusqu'au budget)
    budget: int = 0  # total à dépenser sur la demande (0 : pas de limite)
    got: int = 0
    spent: int = 0

    @property
    def ceiling(self) -> int:
        """Mise maximale de la prochaine vente : jamais au-delà de ce qui reste du budget."""
        return min(self.max_price, max(0, self.budget - self.spent)) if self.budget else self.max_price

    @property
    def done(self) -> bool:
        return bool((self.quantity and self.got >= self.quantity) or (self.budget and self.spent >= self.budget))

    @property
    def several(self) -> bool:
        return self.quantity != 1

    @property
    def progress(self) -> str:
        """Avancement d'une demande de plusieurs exemplaires (vide pour un seul)."""
        if not self.several:
            return ""
        count = f"{self.got}/{self.quantity}" if self.quantity else f"{self.got}"
        money = f"{self.spent:,}" + (f"/{self.budget:,}" if self.budget else "")
        return f"{count} acheté(s), " + f"{money} WB".replace(",", "\u202f")

    @property
    def key(self) -> str:
        return collection_key(self.title)

    def matches(self, auction: Auction) -> bool:
        return (collection_key(auction.title) == self.key and (not self.rarity or auction.rarity == self.rarity)
                and (auction.shiny or not self.shiny) and not (self.favorite and auction.shiny)
                and (not (self.wish or self.favorite) or RARITY_RANK.get(auction.rarity or "", -1) > self.above))

    @property
    def label(self) -> str:
        rarity = f" ({self.rarity})" if self.rarity else ""
        return f"{self.title}{rarity}{' ✨ shiny' if self.shiny else ''} ≤ {self.max_price:,} WB".replace(",", "\u202f")


async def load(db: Database) -> dict[str, Snipe]:
    """Demandes en cours, par clé de titre."""
    return {s.key: s for s in (Snipe(**{k: v for k, v in row.items() if k not in ("wish", "above", "favorite")})
                               for row in await db.kv_get(KV_KEY, []))}


async def _save(db: Database, snipes: dict[str, Snipe]) -> None:
    await db.kv_set(KV_KEY, [{k: v for k, v in asdict(s).items() if k not in ("wish", "above", "favorite")}
                             for s in sorted(snipes.values(), key=lambda s: s.added_at)])


async def add(db: Database, title: str, max_price: int, rarity: str = "", shiny: bool = False, quantity: int = 1,
              budget: int = 0) -> Snipe:
    """Ajoute (ou remplace) la demande de cette carte."""
    snipes = await load(db)
    snipe = Snipe(title.strip(), max_price, rarity.upper(), utcnow().isoformat(), shiny, quantity=quantity,
                  budget=budget)
    if snipe.several:
        await keeps.add(db, snipe.title, snipe.rarity)
    snipes[snipe.key] = snipe
    await _save(db, snipes)
    return snipe


async def record_win(db: Database, title: str, price: int) -> Snipe | None:
    """Compte un exemplaire obtenu ; retire la demande remplie. Renvoie la demande à jour (None : annulée entre-temps)."""
    snipes = await load(db)
    key = collection_key(title)
    if key not in snipes:
        return None
    snipe = replace(snipes[key], got=snipes[key].got + 1, spent=snipes[key].spent + price)
    if snipe.done:
        del snipes[key]
    else:
        snipes[key] = snipe
    await _save(db, snipes)
    return snipe


async def remove(db: Database, title: str) -> Snipe | None:
    snipes = await load(db)
    removed = snipes.pop(collection_key(title), None)
    if removed:
        await _save(db, snipes)
    return removed
