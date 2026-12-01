"""Ventes shiny réelles pour les prix partagés. La moyenne du site ne distingue pas les shiny, et la liste de ses ventes
non plus : le sniper note les enchères shiny qu'il voit, ce worker relit chacune après sa fin et dépose sur le serveur
commun celles que le site dit vendues et shiny, au prix final. Lecture seule, en requêtes de fond. Ni vendeur ni
acheteur ne partent."""

from __future__ import annotations

from datetime import UTC, timedelta

from src.core.client import ApiError
from src.core.timeutils import utcnow
from src.workers.base import Worker

SETTLE_DELAY = timedelta(minutes=3)  # le site règle l'enchère peu après sa fin
GIVE_UP = timedelta(days=2)          # encore pas réglée après : oubliée
PER_PASS = 20
PASS_SECONDS = 300.0


class ShinySales(Worker):
    name = "shiny"

    async def setup(self) -> None:
        await self.db.shiny_backfill(utcnow())

    async def step(self) -> float:
        now = utcnow()
        done, sales, sold = [], [], []
        for row in await self.db.shiny_to_read(now - SETTLE_DELAY, PER_PASS):
            try:
                auction = await self.api.ended_auction(row["auction_id"])
            except ApiError as exc:
                if exc.status != 404:
                    raise
                done.append(row["auction_id"])
                continue
            end = auction.end_at if auction.end_at.tzinfo else auction.end_at.replace(tzinfo=UTC)
            if not auction.status.startswith("settled"):
                if now - end > GIVE_UP:
                    done.append(row["auction_id"])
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
        return PASS_SECONDS
