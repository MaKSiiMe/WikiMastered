"""Ventes shiny réelles pour les prix partagés. La moyenne du site ne distingue pas les shiny, et la liste de ses ventes
non plus : le sniper note les enchères shiny qu'il voit, ce worker relit chacune après sa fin et dépose sur le serveur
commun celles que le site dit vendues et shiny, au prix final. Une enchère annulée est oubliée ; une enchère pas encore
réglée est relue de plus en plus tard, pour ne pas garder les places des suivantes (le 02/12, les mêmes relues sans fin
et 1 280 en attente). Lecture seule, en requêtes de fond. Ni vendeur ni
acheteur ne partent."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, timedelta

from src.core.client import ApiError
from src.core.timeutils import utcnow
from src.workers.base import Worker

SETTLE_DELAY = timedelta(minutes=3)  # le site règle l'enchère peu après sa fin
GIVE_UP = timedelta(days=2)          # encore pas réglée après : oubliée
PER_PASS = 20
MIN_RETRY = timedelta(minutes=30)    # pas réglée : relue après au moins ce délai, puis à âge doublé
PASS_SECONDS = 300.0


class ShinySales(Worker):
    name = "shiny"

    async def setup(self) -> None:
        await self.db.shiny_backfill(utcnow())

    async def step(self) -> float:
        now = utcnow()
        done, sales, sold, waits = [], [], [], []
        unsettled: Counter[str] = Counter()
        for row in await self.db.shiny_to_read(now - SETTLE_DELAY, PER_PASS, now):
            try:
                auction = await self.api.ended_auction(row["auction_id"])
            except ApiError as exc:
                if exc.status != 404:
                    raise
                done.append(row["auction_id"])
                continue
            end = auction.end_at if auction.end_at.tzinfo else auction.end_at.replace(tzinfo=UTC)
            if auction.status == "cancelled":
                done.append(row["auction_id"])
                continue
            if not auction.status.startswith("settled"):
                if now - end > GIVE_UP:
                    done.append(row["auction_id"])
                else:
                    unsettled[auction.status] += 1
                    waits.append((row["auction_id"], now + max(MIN_RETRY, now - end)))
                continue
            if auction.status == "settled_sold" and auction.is_shiny and auction.final_price and auction.rarity:
                sales.append({"auction_id": auction.id, "card_id": row["card_id"], "rarity": auction.rarity,
                              "price": auction.final_price, "ended_at": int(end.timestamp() * 1000)})
                sold.append(row["auction_id"])
            else:
                done.append(row["auction_id"])
        if sales and await self.api.shared.put_shiny(sales):
            done += sold
            self.log.info("%d vente(s) shiny déposée(s) sur le serveur commun", len(sales))
        await self.db.shiny_done(done)
        await self.db.shiny_later(waits)
        if unsettled:
            self.log.info("ventes shiny pas encore réglées, relues plus tard : %s",
                          ", ".join(f"{n} « {status} »" for status, n in unsettled.items()))
        return PASS_SECONDS
