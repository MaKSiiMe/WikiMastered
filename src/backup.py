"""Sauvegarde quotidienne de la base SQLite (BACKUP_TIME, 04:30) et à la demande (/bot sauvegarde sur Discord).

Toute la mémoire du bot tient dans data/wikimastered.db (≈ 180 Mo le 27/10) : ventes observées, cotes, positions,
réglages changés sur Discord. Perdue, le sniper n'estime plus rien pendant des jours.

- Copie à chaud par l'API de sauvegarde de SQLite, dans un fil à part et par petits paquets de pages, depuis un
  instantané de lecture gardé ouvert (WAL) : les écritures du bot continuent, la copie est cohérente. Sans
  l'instantané, chaque écriture du bot entre deux paquets faisait repartir la copie du début (53 s à 1064 s pour
  une base de 386 Mo du 02 au 07/12).
- La copie est vérifiée (PRAGMA quick_check) avant d'être gardée : une sauvegarde abîmée ne remplace rien.
- Compressée (gzip, ≈ ÷ 4) dans BACKUP_DIR (un volume à part : le volume des données peut être perdu sans elle),
  nommée wikimastered-AAAA-MM-JJ-HHMM.db.gz ; les BACKUP_KEEP_COUNT plus récentes sont gardées.
- Interrompue (redéploiement pendant la sauvegarde : 22/11 et 02/12), elle laissait .db.tmp, .db.tmp-journal et
  .db.gz.part dans BACKUP_DIR, jamais supprimés. Désormais : à l'arrêt du bot, la copie s'arrête et efface ses
  fichiers ; s'ils restent quand même (arrêt forcé, coupure), ils sont effacés au démarrage, une alerte Discord le
  dit et la sauvegarde manquée est refaite tout de suite.
- Restauration : docs/INSTALLATION.md, « Sauvegardes ».
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import logging
import shutil
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path

from src.core.timeutils import local_dt, next_local, now_local, sleep_until, utcnow
from src.workers.base import Context

log = logging.getLogger(__name__)

KV_KEY = "last_backup"
PAGES_PER_STEP = 2000  # pages copiées d'un coup (≈ 8 Mo) avant de laisser la main aux écritures du bot
PAUSE_SECONDS = 0.05
ABORT_WAIT_SECONDS = 10  # arrêt du bot : attente du fil de sauvegarde (Docker tue à 20 s)
FREE_SPACE_FACTOR = 1.5  # place libre exigée : copie non compressée + archive, soit ≈ 1,3 × la base
# Fichiers d'une sauvegarde en cours : copie (+ son journal SQLite) et archive pas encore renommée.
LEFTOVER_PATTERNS = ("wikimastered-*.db.tmp", "wikimastered-*.db.tmp-*", "wikimastered-*.db.gz.part")


class Aborted(Exception):
    """Sauvegarde arrêtée en route (arrêt du bot) : ses fichiers sont effacés, rien n'est gardé."""


@dataclass(frozen=True)
class Backup:
    path: Path
    size: int  # octets de l'archive
    db_size: int  # octets de la base
    seconds: float

    def info(self) -> dict:
        return {"at": utcnow().isoformat(), "path": self.path.name, "size": self.size, "db_size": self.db_size,
                "seconds": round(self.seconds, 1)}


def _check(abort: threading.Event | None) -> None:
    if abort is not None and abort.is_set():
        raise Aborted("sauvegarde arrêtée : le bot s'arrête")


def _copy(source: Path, target: Path, abort: threading.Event | None = None) -> None:
    """Copie cohérente d'une base en cours d'écriture, vérifiée ; s'arrête entre deux paquets si `abort` est levé."""
    src = sqlite3.connect(source, timeout=30, isolation_level=None)
    try:
        # Instantané figé jusqu'à la fin de la copie : en WAL, il ne bloque pas les écritures du bot, et la copie ne
        # voit plus de « base modifiée » qui la ferait repartir du début.
        src.execute("BEGIN")
        src.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        dst = sqlite3.connect(target)
        try:
            src.backup(dst, pages=PAGES_PER_STEP, sleep=PAUSE_SECONDS, progress=lambda *_: _check(abort))
            result = dst.execute("PRAGMA quick_check").fetchone()
        finally:
            dst.close()
    finally:
        src.close()
    if not result or result[0] != "ok":
        raise RuntimeError(f"copie abîmée (quick_check : {result[0] if result else 'sans réponse'})")


def _compress(source: Path, target: Path, abort: threading.Event | None = None) -> None:
    with source.open("rb") as raw, gzip.open(target, "wb", compresslevel=6) as out:
        while chunk := raw.read(1 << 20):
            _check(abort)
            out.write(chunk)


def clean_leftovers(directory: Path) -> list[Path]:
    """Efface les fichiers d'une sauvegarde interrompue ; renvoie ceux effacés. Les archives finies (.db.gz) ne sont
    jamais touchées."""
    found = sorted({p for pattern in LEFTOVER_PATTERNS for p in directory.glob(pattern)}) if directory.is_dir() else []
    for path in found:
        path.unlink(missing_ok=True)
    return found


def prune(directory: Path, keep: int) -> list[Path]:
    """Supprime les sauvegardes au-delà des `keep` plus récentes ; renvoie celles supprimées."""
    found = sorted(directory.glob("wikimastered-*.db.gz"), reverse=True)  # le nom commence par la date
    for old in found[keep:]:
        old.unlink(missing_ok=True)
    return found[keep:]


def backup_sync(source: Path, directory: Path, keep: int, abort: threading.Event | None = None) -> Backup:
    """Fait une sauvegarde (bloquant : à lancer dans un fil). `abort` levé : elle s'arrête (Aborted) et efface ses
    fichiers. En cas d'échec, quel qu'il soit, rien d'elle ne reste dans `directory`."""
    started = utcnow()
    directory.mkdir(parents=True, exist_ok=True)
    db_size = source.stat().st_size
    free = shutil.disk_usage(directory).free
    if free < db_size * FREE_SPACE_FACTOR:
        raise RuntimeError(f"pas assez de place dans {directory} : {free >> 20} Mo libres, il en faut "
                           f"≈ {int(db_size * FREE_SPACE_FACTOR) >> 20}")
    stamp = now_local().strftime("%Y-%m-%d-%H%M")
    tmp = directory / f"wikimastered-{stamp}.db.tmp"
    target = directory / f"wikimastered-{stamp}.db.gz"
    partial = directory / f"{target.name}.part"
    try:
        _copy(source, tmp, abort)
        _compress(tmp, partial, abort)
        partial.replace(target)  # l'archive n'existe sous son vrai nom qu'une fois complète
    finally:
        for leftover in (tmp, partial, *directory.glob(f"{tmp.name}-*")):  # copie, archive, journal SQLite
            leftover.unlink(missing_ok=True)
    prune(directory, keep)
    return Backup(target, target.stat().st_size, db_size, (utcnow() - started).total_seconds())


async def run_backup(ctx: Context) -> Backup:
    """Sauvegarde maintenant ; garde le résultat en base et dans le contexte (affiché par /bot etat)."""
    s = ctx.settings
    abort = threading.Event()
    job = asyncio.ensure_future(asyncio.to_thread(backup_sync, ctx.db.path, s.backup_dir, s.backup_keep_count, abort))
    try:
        result = await asyncio.shield(job)
    except asyncio.CancelledError:
        # Arrêt du bot : le fil s'arrête au prochain paquet et efface ses fichiers, avant que Docker ne tue le
        # processus (stop_grace_period). Sans ça, il continuait jusqu'au SIGKILL et laissait ses fichiers.
        abort.set()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await asyncio.wait_for(job, ABORT_WAIT_SECONDS)
        raise
    ctx.last_backup = result.info()
    await ctx.db.kv_set(KV_KEY, ctx.last_backup)
    log.info("sauvegarde %s : %d Mo (base %d Mo) en %.0f s", result.path.name, result.size >> 20,
             result.db_size >> 20, result.seconds)
    return result


def describe(info: dict | None) -> str:
    """Ligne de /bot etat : dernière sauvegarde."""
    if not info:
        return "aucune sauvegarde faite depuis le démarrage"
    when = datetime.fromisoformat(info["at"]).astimezone(now_local().tzinfo)
    return f"{when:%d/%m %H:%M} · {info['size'] >> 20} Mo (base {info['db_size'] >> 20} Mo)"


async def purge_observed(ctx: Context) -> int:
    """Efface les ventes observées de plus de QUOTE_OBSERVED_KEEP_DAYS jours (voir Database.purge_observed). La place est
    reprise par les ventes suivantes : le fichier ne grossit plus, la sauvegarde rétrécit tout de suite."""
    days = ctx.settings.quote_observed_keep_days
    if days <= 0:
        return 0
    try:
        purged = await ctx.db.purge_observed(utcnow() - timedelta(days=days), ctx.settings.quote_recent_sales)
    except Exception:  # noqa: BLE001 - une purge ratée ne doit pas empêcher la sauvegarde
        log.exception("Purge des ventes observées impossible")
        return 0
    if purged:
        log.info("ventes observées : %d effacée(s), de plus de %d jours (shiny et cartes rarement vendues gardées)",
                 purged, days)
    return purged


async def backup_loop(ctx: Context) -> None:
    """Chaque jour à BACKUP_TIME : purge des vieilles ventes observées, puis sauvegarde ; un échec prévient une fois
    par jour, jamais le bot."""
    ctx.last_backup = await ctx.db.kv_get(KV_KEY, {})
    interrupted = await recover_interrupted(ctx)
    if interrupted or missed(ctx.last_backup, ctx.settings.backup_time):
        if not interrupted and ctx.settings.backup_enabled:
            log.info("sauvegarde de %s manquée (bot arrêté à ce moment-là) : refaite maintenant",
                     ctx.settings.backup_time.strftime("%H:%M"))
        await backup_now(ctx)
    while True:
        await sleep_until(next_local(ctx.settings.backup_time))
        await purge_observed(ctx)
        await backup_now(ctx)


def missed(last: dict | None, at: time, now: datetime | None = None) -> bool:
    """La dernière sauvegarde date d'avant le dernier passage de BACKUP_TIME : le bot était arrêté à ce moment-là
    (redéploiement pendant la sauvegarde, arrêtée proprement sans laisser de fichiers) ou n'en a jamais fait."""
    now = now or now_local()
    slot = next_local(at, now)
    slot = local_dt(slot.date() - timedelta(days=1), at)  # le dernier passage, déjà écoulé
    return not last or datetime.fromisoformat(last["at"]) < slot


async def recover_interrupted(ctx: Context) -> bool:
    """Au démarrage : efface les restes d'une sauvegarde interrompue (le bot arrêté pendant la copie) et le dit sur
    Discord. Renvoie True s'il y en avait : cette sauvegarde-là est à refaire."""
    try:
        removed = await asyncio.to_thread(clean_leftovers, ctx.settings.backup_dir)
    except OSError as exc:
        log.exception("Restes de sauvegarde impossibles à effacer")
        ctx.notifier.warning("Sauvegarde : restes impossibles à effacer", f"{type(exc).__name__} : {exc}"[:500],
                             important=True)
        return False
    if not removed:
        return False
    names = ", ".join(p.name for p in removed)
    log.warning("sauvegarde interrompue : %s effacé(s)", names)
    ctx.notifier.warning("Sauvegarde interrompue", f"Le bot s'est arrêté pendant une sauvegarde (redéploiement ?). "
                         f"Restes effacés : {names}"[:400] + (". La sauvegarde est refaite maintenant." if
                                                              ctx.settings.backup_enabled else "."), important=True)
    return True


async def backup_now(ctx: Context) -> None:
    """Sauvegarde si elle est activée ; prévient sur Discord du résultat, jamais d'exception (sauf arrêt du bot)."""
    if not (ctx.settings.backup_enabled and ctx.settings.backup_keep_count > 0):
        return
    try:
        result = await run_backup(ctx)
        ctx.notifier.info("Sauvegarde faite", f"{result.path.name} : {result.size >> 20} Mo en "
                          f"{result.seconds:.0f} s, {ctx.settings.backup_keep_count} gardées.", important=False)
    except Exception as exc:  # noqa: BLE001 - une sauvegarde ratée ne doit pas arrêter le bot
        log.exception("Sauvegarde impossible")
        ctx.notifier.warning("Sauvegarde impossible", f"{type(exc).__name__} : {exc}"[:500], important=True)
