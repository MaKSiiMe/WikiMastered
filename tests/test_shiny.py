"""Ventes shiny (workers/shiny.py) : seules les ventes que le site dit réglées, vendues et shiny partent, au prix final."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from src.core.database import Database, iso
from src.core.models import Auction
from src.core.timeutils import utcnow
from src.workers.shiny import ShinySales


def auction(auction_id, status, shiny, price, end):
    return Auction.model_validate({"id": auction_id, "card": {"id": "c", "wikipedia_title": "Lyon", "rarity": "L"},
                                   "status": status, "end_at": end.isoformat(), "base_amount": 10, "final_price": price,
                                   "snapshot_rarity": "L", "is_shiny": shiny})


@pytest.mark.asyncio
async def test_only_settled_shiny_sales_are_shared_and_pending_ones_wait(tmp_path):
    db = Database(tmp_path / "t.db")
    await db.connect()
    now = utcnow()
    end = now - timedelta(minutes=10)
    rows = [{"auction_id": i, "card_id": "c", "title": "Lyon", "rarity": "L", "is_shiny": shiny, "current_bid": 5,
             "base_amount": 5, "min_bid": 6, "end_at": iso(end), "seen_at": iso(end - timedelta(hours=1))}
            for i, shiny in (("vendue", 1), ("invendue", 1), ("en-cours", 1), ("ordinaire", 0))]
    await db.upsert_auctions(rows)
    await db.harvest_ended_auctions(now - timedelta(minutes=2))
    assert {r["auction_id"] for r in await db.shiny_to_read(now, 10)} == {"vendue", "invendue", "en-cours"}

    details = {"vendue": auction("vendue", "settled_sold", True, 9000, end),
               "invendue": auction("invendue", "settled_unsold", True, None, end),
               "en-cours": auction("en-cours", "active", True, None, end)}
    sent, accept = [], [False]

    async def put_shiny(sales):
        sent.append(sales)
        return accept[0]

    async def ended_auction(auction_id):
        return details[auction_id]

    api = SimpleNamespace(ended_auction=ended_auction, shared=SimpleNamespace(put_shiny=put_shiny))
    ctx = SimpleNamespace(settings=None, api=api, db=db, notifier=SimpleNamespace(for_topic=lambda topic: None))
    worker = ShinySales(ctx)
    await worker.step()  # serveur indisponible : la vente reste à déposer
    assert [(s["auction_id"], s["price"], s["rarity"]) for s in sent[0]] == [("vendue", 9000, "L")]
    assert [r["auction_id"] for r in await db.shiny_to_read(now, 10)] == ["vendue"]
    accept[0] = True
    await worker.step()
    assert await db.shiny_to_read(now, 10) == []  # « en-cours » repoussée
    assert [r["auction_id"] for r in await db.shiny_to_read(now, 10, now + timedelta(hours=1))] == ["en-cours"]
    await db.close()


@pytest.mark.asyncio
async def test_unsettled_auctions_do_not_hold_back_older_ones(tmp_path, monkeypatch):
    monkeypatch.setattr("src.workers.shiny.PER_PASS", 2)
    db = Database(tmp_path / "t.db")
    await db.connect()
    now = utcnow()
    statuses = {"annulee": "cancelled", "bloquee": "active", "ancienne": "settled_unsold"}
    ends = {i: now - timedelta(minutes=m) for i, m in (("annulee", 10), ("bloquee", 20), ("ancienne", 30))}
    await db.upsert_auctions([{"auction_id": i, "card_id": "c", "title": "Lyon", "rarity": "L", "is_shiny": 1,
                               "current_bid": 5, "base_amount": 5, "min_bid": 6, "end_at": iso(end),
                               "seen_at": iso(end - timedelta(hours=1))} for i, end in ends.items()])
    await db.harvest_ended_auctions(now - timedelta(minutes=2))
    read = []

    async def ended_auction(auction_id):
        read.append(auction_id)
        return auction(auction_id, statuses[auction_id], True, None, ends[auction_id])

    api = SimpleNamespace(ended_auction=ended_auction, shared=SimpleNamespace(put_shiny=None))
    ctx = SimpleNamespace(settings=None, api=api, db=db, notifier=SimpleNamespace(for_topic=lambda topic: None))
    worker = ShinySales(ctx)
    await worker.step()
    await worker.step()
    assert read == ["annulee", "bloquee", "ancienne"]
    assert [r["auction_id"] for r in await db.shiny_to_read(now, 10, now + timedelta(hours=1))] == ["bloquee"]
    await db.close()


@pytest.mark.asyncio
async def test_backfill_runs_only_once(tmp_path):
    db = Database(tmp_path / "t.db")
    await db.connect()
    now = utcnow()
    await db.db.execute("INSERT INTO observed_sales (auction_id, card_id, is_shiny, price, ended_at) "
                        "VALUES ('a', 'c', 1, 5, ?)", (iso(now - timedelta(days=1)),))
    await db.shiny_backfill(now)
    assert [r["auction_id"] for r in await db.shiny_to_read(now, 10)] == ["a"]
    await db.shiny_done(["a"])
    await db.shiny_backfill(now)  # redémarrage
    assert await db.shiny_to_read(now, 10) == []
    await db.close()
