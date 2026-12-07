"""Façade typée au-dessus du client : les workers ne manipulent que des modèles."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

from src.core.client import MutationResult, WikiMastersClient
from src.core.models import (
    Auction, AuctionDetail, Balance, CollectionPage, CollectionStats, MarketPage, MyBids, MyListingsInfo,
    OwnedCard, SalesSummary, TradesList,
)
from src.core.shared_prices import SharedPrices

log = logging.getLogger(__name__)

COLLECTION_PAGE_SIZE = 50
MAX_COLLECTION_PAGES = 1000  # garde-fou : 50 000 exemplaires (26 500 le 07/12) ; au-delà, « Collection tronquée »
# Une lecture de toute la collection (≈ 530 pages, ≈ 70 Mio en mémoire le 07/12) sert aux workers qui la demandent
# dans les minutes qui suivent, au lieu d'être refaite (et gardée deux fois en mémoire en même temps).
FULL_COLLECTION_REUSE_SECONDS = 300
BULK_DISCARD_MAX = 50


class WikiMastersAPI:
    def __init__(self, client: WikiMastersClient, shared: SharedPrices | None = None):
        self.client = client
        self.shared = shared  # cache de prix partagé (core/shared_prices.py), facultatif
        self._full_lock = asyncio.Lock()  # une seule lecture de toute la collection à la fois
        # Dernière lecture de toute la collection : (fin, en monotonic ; écritures du bot à son début ; exemplaires).
        self._full: tuple[float, int, list[OwnedCard]] | None = None

    @property
    def user_id(self) -> str | None:
        return self.client.user_id

    # ------------------------------------------------------------- lecture
    async def balance(self) -> int:
        return Balance.model_validate(await self.client.get("balance")).balance

    async def collection_stats(self) -> CollectionStats:
        return CollectionStats.model_validate(await self.client.get("collection_stats"))

    async def collection_page(self, page: int, sort: str = "added", q: str = "",
                              background: bool = False, rarity: str | list[str] = "") -> CollectionPage:
        """Une page de ma collection ; `rarity` : seulement cette rareté (ou ces raretés)."""
        return CollectionPage.model_validate(await self.client.get("collection_page", page=page, sort=sort, q=q,
                                                                   rarity=rarity, background=background))

    async def iter_collection(self, q: str = "", background: bool = False) -> AsyncIterator[OwnedCard]:
        """Parcourt toute la collection (pages de 50 à partir de 0) [WR api.js loadCollection].

        Lire 8 000 exemplaires prend plusieurs minutes : une carte gagnée ou vendue entre-temps décale
        les pages. Un exemplaire revu est ignoré ; un exemplaire manqué ne sera simplement ni vendu ni
        défaussé à ce passage (on ne vend jamais que des exemplaires vus, le dernier est toujours gardé)."""
        seen: set[str] = set()
        repeated = 0
        for page in range(MAX_COLLECTION_PAGES):
            result = await self.collection_page(page, q=q, background=background)
            raw_count = len(result.collection)
            for row in result.own_rows():
                if row.id in seen:
                    repeated += 1
                    continue
                seen.add(row.id)
                yield row
            if raw_count < COLLECTION_PAGE_SIZE:
                break
        else:
            log.warning("Collection tronquée à %d pages", MAX_COLLECTION_PAGES)
        if repeated:
            log.info("collection modifiée pendant la lecture : %d exemplaire(s) revu(s) ignoré(s)", repeated)

    async def load_collection(self, q: str = "", background: bool = False) -> list[OwnedCard]:
        """Toute la collection (ou la recherche `q`). Sans `q` : une seule lecture à la fois, et une lecture finie
        depuis moins de FULL_COLLECTION_REUSE_SECONDS est réutilisée si le bot n'a rien écrit depuis son début (une
        étiquette posée, une carte vendue ou défaussée la rendrait fausse) ; puis oubliée, pour ne pas rester en
        mémoire."""
        if q:
            return [row async for row in self.iter_collection(q, background)]
        async with self._full_lock:
            if (self._full and time.monotonic() - self._full[0] < FULL_COLLECTION_REUSE_SECONDS
                    and self._full[1] == self.client.writes):
                return list(self._full[2])
            self._full = None
            writes = self.client.writes
            rows = [row async for row in self.iter_collection("", background)]
            self._full = done = (time.monotonic(), writes, rows)
        asyncio.get_running_loop().call_later(FULL_COLLECTION_REUSE_SECONDS, self._forget_full, done)
        return list(rows)

    def _forget_full(self, done: tuple[float, int, list[OwnedCard]]) -> None:
        if self._full is done:
            self._full = None

    async def load_tagged(self, tag_id: str, background: bool = True) -> list[OwnedCard]:
        """Mes exemplaires qui portent cette étiquette (/api/my-collection?tag_id=…), page après page : une requête
        pour quelques cartes, au lieu de relire toute la collection (18 000 exemplaires, 20 min le 21/11)."""
        rows: dict[str, OwnedCard] = {}
        for page in range(MAX_COLLECTION_PAGES):
            result = CollectionPage.model_validate(await self.client.get(
                "collection_tagged", tag_id=tag_id, page=page, background=background))
            rows.update({row.id: row for row in result.rows()})
            if len(result.collection) < COLLECTION_PAGE_SIZE:
                break
        return list(rows.values())

    async def load_player_collection(self, username: str, tag_id: str = "") -> tuple[list[OwnedCard], dict[str, Any]]:
        """Collection publique d'un joueur, en requêtes de fond : (exemplaires, autres clés de la première réponse)."""
        rows: dict[str, OwnedCard] = {}
        extra: dict[str, Any] = {}
        for page in range(MAX_COLLECTION_PAGES):
            result = CollectionPage.model_validate(await self.client.get(
                "player_collection", username=username, page=page, tag_id=tag_id, background=True))
            if page == 0:
                extra = dict(result.model_extra or {})
            rows.update({row.id: row for row in result.rows()})
            if len(result.collection) < COLLECTION_PAGE_SIZE:
                break
        return list(rows.values()), extra

    async def wishlist_catalog_page(self, page: int) -> dict[str, Any]:
        """Une page de ma liste de souhaits, avec les amis qui possèdent chaque carte, en requête de fond."""
        data = await self.client.get("wishlist_catalog", page=page, background=True)
        return data if isinstance(data, dict) else {}

    async def friend_wishlisted(self, username: str) -> tuple[list[OwnedCard], set[str]]:
        """Les exemplaires de ce joueur qui sont dans ma liste de souhaits, et les identifiants déjà pris par un échange."""
        rows: dict[str, OwnedCard] = {}
        pending: set[str] = set()
        for page in range(MAX_COLLECTION_PAGES):
            data = await self.client.get("friend_wishlisted", username=username, page=page, background=True)
            result = CollectionPage.model_validate(data)
            rows.update({row.id: row for row in result.rows()})
            pending.update(str(i) for i in (result.model_extra or {}).get("pendingTradeCardIds") or [])
            if len(result.collection) < COLLECTION_PAGE_SIZE:
                break
        return list(rows.values()), pending

    async def market_page(self, *, page: int = 1, sort: str = "ending_soon", q: str = "", limit: int = 50,
                          rarity: str | list[str] = "", background: bool = False) -> tuple[list[Auction], bool]:
        """Une page du marché ; `rarity` : une rareté ou une liste (une seule requête pour L et UR)."""
        result = MarketPage.model_validate(
            await self.client.get("market_page", page=page, sort=sort, q=q, limit=limit, rarity=rarity,
                                  background=background)
        )
        return result.items(), result.hasMore

    async def price_history(self, card_id: str, *, wait: bool = True, background: bool = False) -> dict[str, Any]:
        """Historique des prix d'une carte, par rareté et par semaine (fiche de la carte) : réponse brute. Avec les
        prix partagés (SHARED_PRICES_URL), une lecture récente d'un autre participant évite la requête au site, et
        chaque lecture du site y est déposée."""
        if self.shared and (shared := await self.shared.get(card_id)) is not None:
            return shared
        data = await self.client.get("price_history", card_id=card_id, wait=wait, background=background)
        data = data if isinstance(data, dict) else {}
        if self.shared:
            self.shared.put(card_id, data)
        return data

    async def reprice(self, auction_id: str, amount: int) -> MutationResult:
        """Baisse la mise de départ d'une de mes ventes (une fois, sans mise, après la moitié de la durée)."""
        return await self.client.mutate("reprice_listing", auction_id=auction_id, amount=amount)

    async def settle(self, auction_id: str) -> MutationResult:
        """Finalise une enchère finie que le site n'a pas encore réglée."""
        return await self.client.mutate("settle_auction", auction_id=auction_id)

    async def showcase(self) -> dict[str, Any]:
        """Mes vitrines : {galleries: [...], showcase: [...]} (réponse brute)."""
        data = await self.client.get("showcase")
        return data if isinstance(data, dict) else {}

    async def save_gallery(self, index: int, layout: str, name: str, copy_ids: list[str],
                           captions: list[str | None]) -> MutationResult:
        """Enregistre une vitrine : disposition, nom, exemplaires dans l'ordre, légendes (frise : dates)."""
        return await self.client.mutate("showcase_gallery", gallery_index=index, layout=layout, name=name,
                                        user_card_ids=copy_ids, captions=captions)

    async def auction(self, auction_id: str, *, urgent: bool = False) -> Auction:
        return AuctionDetail.model_validate(
            await self.client.get("auction_detail", urgent=urgent, auction_id=auction_id)).auction

    async def ended_auction(self, auction_id: str) -> Auction:
        """Fiche d'une enchère finie, après toutes les autres requêtes."""
        return AuctionDetail.model_validate(
            await self.client.get("auction_detail", background=True, auction_id=auction_id)).auction

    async def sales_summary(self, card_id: str, *, wait: bool = True, background: bool = False) -> SalesSummary:
        return SalesSummary.model_validate(await self.client.get("sales_summary", card_id=card_id, wait=wait,
                                                                 background=background))

    async def my_bids(self) -> list[Auction]:
        """Enchères sur lesquelles j'ai misé (/api/marketplace?mine=1, clé `bidding`)."""
        return MyBids.model_validate(await self.client.get("my_bids")).bid_items()

    async def active_trades(self) -> TradesList:
        return TradesList.model_validate(await self.client.get("active_trades"))

    async def my_listings_raw(self) -> Any:
        return await self.client.get("my_listings")

    async def listing_slots(self) -> tuple[int | None, int]:
        """(ventes en cours, maximum simultané). Le site limite à 5 ventes (relevé du 14/10/2026).
        Ventes en cours : None si le site ne les compte pas."""
        info = MyListingsInfo.model_validate(await self.my_listings_raw())
        return info.sellingCount, info.maxConcurrentAuctions or 5

    async def protected_owned_ids(self, owned_ids: set[str]) -> set[str]:
        """Exemplaires engagés dans un échange en attente : jamais vendus ni défaussés.

        /api/marketplace/mine ne renvoie que des compteurs : les exemplaires déjà en vente
        sont suivis par la base locale (table listings) et refusés par le serveur sinon."""
        protected: set[str] = set()
        for trade in (await self.active_trades()).trades:
            if trade.status == "pending":
                protected.update(i.user_card_id for i in trade.items if i.user_card_id)
        return protected & owned_ids

    # ------------------------------------------------------------ écriture
    async def achievements_check(self) -> MutationResult:
        return await self.client.mutate("achievements_check")

    async def claim_achievement(self, achievement_id: str) -> MutationResult:
        return await self.client.mutate("claim_achievement", achievement_id=achievement_id)

    async def mark_notifications_read(self, ids: list[str]) -> MutationResult:
        return await self.client.mutate("mark_notifications_read", ids=ids)

    async def place_bid(self, auction_id: str, amount: int, *, live: bool | None = None) -> MutationResult:
        # Mise du sniper dans les dernières secondes : elle passe devant les requêtes des autres workers.
        return await self.client.mutate("place_bid", live=live, urgent=True, auction_id=auction_id,
                                        amount=int(amount))

    async def create_listing(self, owned_card_id: str, base_amount: int, duration_minutes: int) -> MutationResult:
        return await self.client.mutate(
            "create_listing", owned_card_id=owned_card_id,
            base_amount=int(base_amount), duration_minutes=int(duration_minutes),
        )

    async def bulk_discard(self, owned_card_ids: list[str]) -> MutationResult:
        if not 0 < len(owned_card_ids) <= BULK_DISCARD_MAX:
            raise ValueError(f"1 à {BULK_DISCARD_MAX} exemplaires par lot")
        return await self.client.mutate("bulk_discard", owned_card_ids=list(owned_card_ids))
