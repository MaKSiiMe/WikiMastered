"""Sauvegarde quotidienne de la base : copie cohérente, vérifiée, compressée, rotation."""

from __future__ import annotations

import gzip
import sqlite3
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from src import backup
from tests.test_integration import make_client, make_context


def make_db(path: Path, rows: int = 2000) -> None:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE sales (id INTEGER PRIMARY KEY, title TEXT, price INTEGER)")
    conn.executemany("INSERT INTO sales (title, price) VALUES (?, ?)", [(f"Carte {i}", i) for i in range(rows)])
    conn.commit()
    conn.close()


def test_backup_is_a_verified_compressed_copy_and_old_ones_are_pruned(tmp_path):
    source, target = tmp_path / "wikimastered.db", tmp_path / "backups"
    make_db(source)
    live = sqlite3.connect(source)  # le bot garde sa connexion ouverte et écrit pendant la sauvegarde
    live.execute("INSERT INTO sales (title, price) VALUES ('récent', 1)")
    live.commit()
    for day in range(1, 9):
        target.mkdir(exist_ok=True)
        (target / f"wikimastered-2026-10-0{day}-0430.db.gz").write_bytes(b"ancienne")
    result = backup.backup_sync(source, target, keep=3)
    live.close()
    assert result.path.name.startswith("wikimastered-") and result.path.suffix == ".gz"
    assert sorted(p.name for p in target.glob("*.gz"))[-1] == result.path.name
    assert len(list(target.glob("wikimastered-*.db.gz"))) == 3  # les 3 plus récentes
    assert not list(target.glob("*.tmp")) and not list(target.glob("*.part"))
    restored = tmp_path / "restored.db"
    restored.write_bytes(gzip.decompress(result.path.read_bytes()))
    conn = sqlite3.connect(restored)
    assert conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0] == 2001  # écriture en cours comprise
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    conn.close()
    assert result.size < result.db_size  # compressée


def test_backup_refuses_when_there_is_not_enough_room(tmp_path, monkeypatch):
    source = tmp_path / "wikimastered.db"
    make_db(source)
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda _: type("U", (), {"free": 10})())
    with pytest.raises(RuntimeError, match="pas assez de place"):
        backup.backup_sync(source, tmp_path / "backups", keep=7)
    assert not list((tmp_path / "backups").glob("*"))  # rien de commencé


@pytest.mark.asyncio
async def test_backup_now_records_the_result_for_state(tmp_path):
    client, notifier = make_client(tmp_path, lambda r: httpx.Response(404), backup_dir=tmp_path / "sauvegardes",
                                   backup_keep_count=2)
    ctx = await make_context(tmp_path, client, notifier)
    assert "aucune sauvegarde" in backup.describe(ctx.last_backup)
    result = await backup.run_backup(ctx)
    assert (tmp_path / "sauvegardes" / result.path.name).exists()
    assert ctx.last_backup["path"] == result.path.name
    assert (await ctx.db.kv_get(backup.KV_KEY))["path"] == result.path.name
    assert "Mo" in backup.describe(ctx.last_backup)
    await ctx.db.close()


@pytest.mark.asyncio
async def test_old_observed_sales_are_purged_except_shiny_and_rarely_sold_cards(tmp_path):
    """12/11 : 733 000 ventes observées en 30 jours (320 Mo). QUOTE_OBSERVED_KEEP_DAYS efface les plus anciennes, sauf les
    shiny et l'historique d'une carte trop peu vendue depuis pour être estimée sans lui."""
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from src.backup import purge_observed
    from src.core.database import Database

    db = Database(tmp_path / "t.db")
    await db.connect()
    now = datetime.now(UTC)
    rows = []
    for card, old, recent, shiny in (("often", 6, 5, 0), ("rare", 3, 2, 0), ("shiny", 4, 6, 1)):
        ages = [25 + i for i in range(old)] + [1 + i for i in range(recent)]
        rows += [(f"{card}-{i}", card, "L", shiny, 100, (now - timedelta(days=d)).isoformat())
                 for i, d in enumerate(ages)]
    await db.db.executemany("INSERT INTO observed_sales (auction_id, card_id, title, rarity, is_shiny, price, ended_at)"
                            " VALUES (?, ?, 't', ?, ?, ?, ?)", rows)
    await db.db.commit()
    ctx = SimpleNamespace(db=db, settings=SimpleNamespace(quote_observed_keep_days=0, quote_recent_sales=5))
    assert await purge_observed(ctx) == 0  # coupé par défaut
    ctx.settings.quote_observed_keep_days = 20
    assert await purge_observed(ctx) == 6 and await purge_observed(ctx) == 0
    left = {r["card_id"]: r["n"] for r in await db._all(
        "SELECT card_id, COUNT(*) AS n FROM observed_sales GROUP BY card_id")}
    assert left == {"often": 5, "rare": 5, "shiny": 10}
    await db.close()



def test_a_failed_backup_leaves_nothing_behind(tmp_path, monkeypatch):
    """22/11 et 02/12 : copie interrompue, .db.tmp, .db.tmp-journal et .db.gz.part restés dans le volume."""
    source, target = tmp_path / "wikimastered.db", tmp_path / "backups"
    make_db(source)

    def broken(_src, out, _abort=None):
        out.write_bytes(b"moitie d'archive")
        raise OSError("disque plein")

    monkeypatch.setattr(backup, "_compress", broken)
    with pytest.raises(OSError, match="disque plein"):
        backup.backup_sync(source, target, keep=7)
    assert not list(target.iterdir())


def test_a_backup_stops_and_cleans_up_when_asked(tmp_path):
    import threading

    source, target = tmp_path / "wikimastered.db", tmp_path / "backups"
    make_db(source, rows=20000)
    abort = threading.Event()
    abort.set()
    with pytest.raises(backup.Aborted):
        backup.backup_sync(source, target, keep=7, abort=abort)
    assert not list(target.iterdir())


def test_leftovers_of_an_interrupted_backup_are_cleaned_but_archives_kept(tmp_path):
    for name in ("wikimastered-2026-12-02-0430.db.tmp", "wikimastered-2026-12-02-0430.db.tmp-journal",
                 "wikimastered-2026-11-22-0430.db.gz.part", "wikimastered-2026-12-01-0430.db.gz", "notes.txt"):
        (tmp_path / name).write_bytes(b"x")
    removed = backup.clean_leftovers(tmp_path)
    assert {p.name for p in removed} == {"wikimastered-2026-12-02-0430.db.tmp",
                                         "wikimastered-2026-12-02-0430.db.tmp-journal",
                                         "wikimastered-2026-11-22-0430.db.gz.part"}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["notes.txt", "wikimastered-2026-12-01-0430.db.gz"]
    assert backup.clean_leftovers(tmp_path / "absent") == []


@pytest.mark.asyncio
async def test_startup_cleans_leftovers_warns_on_discord_and_backs_up_again(tmp_path):
    folder = tmp_path / "sauvegardes"
    folder.mkdir()
    (folder / "wikimastered-2026-12-02-0430.db.tmp").write_bytes(b"x")
    (folder / "wikimastered-2026-12-02-0430.db.tmp-journal").write_bytes(b"x")
    client, notifier = make_client(tmp_path, lambda r: httpx.Response(404), backup_dir=folder, backup_keep_count=2)
    ctx = await make_context(tmp_path, client, notifier)
    assert await backup.recover_interrupted(ctx)
    assert ("WARNING", "Sauvegarde interrompue") in notifier.sent
    await backup.backup_now(ctx)
    assert ("INFO", "Sauvegarde faite") in notifier.sent
    assert [p.suffix for p in folder.iterdir()] == [".gz"]
    assert not await backup.recover_interrupted(ctx)  # plus rien à effacer : pas de deuxième alerte
    await ctx.db.close()


@pytest.mark.asyncio
async def test_a_failed_backup_is_reported_on_discord(tmp_path, monkeypatch):
    client, notifier = make_client(tmp_path, lambda r: httpx.Response(404), backup_dir=tmp_path / "sauvegardes",
                                   backup_keep_count=2)
    ctx = await make_context(tmp_path, client, notifier)

    def broken(*_args):
        raise RuntimeError("copie abîmée (quick_check : page 12)")

    monkeypatch.setattr(backup, "_copy", broken)
    await backup.backup_now(ctx)  # jamais d'exception : le bot continue
    assert ("WARNING", "Sauvegarde impossible") in notifier.sent
    assert not list((tmp_path / "sauvegardes").iterdir())
    await ctx.db.close()


@pytest.mark.asyncio
async def test_stopping_the_bot_during_a_backup_stops_the_copy_and_cleans_up(tmp_path, monkeypatch):
    import asyncio
    import threading

    client, notifier = make_client(tmp_path, lambda r: httpx.Response(404), backup_dir=tmp_path / "sauvegardes",
                                   backup_keep_count=2)
    ctx = await make_context(tmp_path, client, notifier)
    started, finished = threading.Event(), threading.Event()
    real_copy = backup._copy

    def slow_copy(source, target, abort=None):
        real_copy(source, target)
        started.set()
        abort.wait(5)  # une longue copie, arrêtée par le bot
        try:
            backup._check(abort)
        finally:
            finished.set()

    monkeypatch.setattr(backup, "_copy", slow_copy)
    task = asyncio.create_task(backup.run_backup(ctx))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()  # le fil s'est arrêté avant que run_backup ne rende la main
    assert not list((tmp_path / "sauvegardes").iterdir())
    await ctx.db.close()


def test_a_backup_missed_while_the_bot_was_stopped_is_detected():
    """Redéploiement à 04:33 : la copie s'arrête proprement (aucun reste), mais celle du jour est à refaire."""
    from datetime import time

    from src.core.timeutils import PARIS

    at = time(4, 30)
    now = datetime(2026, 12, 2, 4, 40, tzinfo=PARIS)
    yesterday = {"at": datetime(2026, 12, 1, 4, 56, tzinfo=PARIS).isoformat()}
    today = {"at": datetime(2026, 12, 2, 4, 37, tzinfo=PARIS).isoformat()}
    assert backup.missed(yesterday, at, now)
    assert not backup.missed(today, at, now)
    assert not backup.missed(yesterday, at, datetime(2026, 12, 2, 3, 0, tzinfo=PARIS))  # pas encore l'heure
    assert backup.missed({}, at, now) and backup.missed(None, at, now)  # jamais faite


def test_a_backup_finishes_while_the_bot_keeps_writing(tmp_path, monkeypatch):
    """02-07/12 : 53 s à 1064 s pour la même base. Chaque écriture du bot entre deux paquets faisait repartir la
    copie du début ; depuis un instantané, elle avance sans recommencer. Ici, le bot écrit entre chaque paquet."""
    source, target = tmp_path / "wikimastered.db", tmp_path / "backups"
    make_db(source, rows=20000)
    monkeypatch.setattr(backup, "PAGES_PER_STEP", 5)
    pages = sqlite3.connect(source).execute("PRAGMA page_count").fetchone()[0]
    live = sqlite3.connect(source, timeout=5)  # la connexion du bot
    steps, real_check = [0], backup._check

    def bot_writes_between_steps(abort):
        steps[0] += 1
        if steps[0] > 2 * pages // 5 + 10:  # la copie recommence sans fin : on l'arrête
            raise backup.Aborted("copie repartie du début")
        live.execute("INSERT INTO sales (title, price) VALUES ('pendant', 1)")  # jamais bloqué
        live.commit()
        real_check(abort)

    monkeypatch.setattr(backup, "_check", bot_writes_between_steps)
    result = backup.backup_sync(source, target, keep=3)
    live.close()
    restored = tmp_path / "restored.db"
    restored.write_bytes(gzip.decompress(result.path.read_bytes()))
    conn = sqlite3.connect(restored)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0] == 20000  # la base au début de la copie
    conn.close()
