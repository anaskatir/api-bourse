"""Rafraîchissement périodique de la cote et historisation quotidienne."""

from __future__ import annotations

import logging

from apscheduler.schedulers.background import BackgroundScheduler

from app.cache import TtlCache
from app.db import persist_snapshot, snapshot_depuis_base
from app.models import SnapshotMarche
from app.scraper import ScraperError, fetch_snapshot

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 600
REFRESH_MINUTES = 10

market_cache = TtlCache[SnapshotMarche](ttl_seconds=CACHE_TTL_SECONDS)
_scheduler: BackgroundScheduler | None = None


def refresh_market(force: bool = False) -> SnapshotMarche:
    if not force:
        cached = market_cache.get()
        if cached is not None and cached.actions:
            return cached
    snapshot = fetch_snapshot()
    if not snapshot.actions:
        raise ScraperError("Cote vide renvoyée par la source")
    market_cache.set(snapshot)
    try:
        persist_snapshot(snapshot)
    except Exception:  # noqa: BLE001
        logger.exception("Impossible d'écrire le snapshot SQLite")
    logger.info("Cote rafraîchie: %s actions via %s", len(snapshot.actions), snapshot.source)
    return snapshot


def start_scheduler() -> None:
    """Cache 10 min + upsert quotidien.

    Pendant la séance (lun–ven 9h30–15h30 Casablanca) le scrape 10 min alimente
    les barres du jour (cours_courant). Un job 15h40 fige la clôture.
    """
    global _scheduler
    if _scheduler and _scheduler.running:
        return
    _scheduler = BackgroundScheduler(timezone="Africa/Casablanca")
    _scheduler.add_job(
        lambda: refresh_market(force=True),
        "interval",
        minutes=REFRESH_MINUTES,
        id="bvc-refresh",
    )
    _scheduler.add_job(
        lambda: refresh_market(force=True),
        "cron",
        day_of_week="mon-fri",
        hour=15,
        minute=40,
        id="bvc-close",
        timezone="Africa/Casablanca",
    )
    _scheduler.start()
    try:
        refresh_market(force=True)
    except ScraperError as exc:
        logger.warning("Premier scrape en échec: %s", exc)
        repli = snapshot_depuis_base()
        if repli:
            market_cache.set(repli)
            logger.info(
                "Cote servie depuis SQLite en attendant un scrape réussi: %s actions",
                len(repli.actions),
            )
