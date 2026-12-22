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


def _job_essai_jour() -> None:
    """Applique la strat essai du jour (paper). Erreurs loguées, jamais fatales."""
    try:
        from app.essai import appliquer_tous

        appliquer_tous(force=False)
    except Exception:  # noqa: BLE001
        logger.exception("Job essai-jour en échec")


def _job_opcvm_asfim() -> None:
    """Rafraîchit le tableau hebdomadaire officiel des OPCVM depuis ASFIM."""
    try:
        from app.opcvm import obtenir_opcvm

        obtenir_opcvm(force_refresh=True)
    except Exception:  # noqa: BLE001
        logger.exception("Job opcvm-asfim en échec")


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
    # Essai paper : après clôture + marge pour figer les barres
    _scheduler.add_job(
        _job_essai_jour,
        "cron",
        day_of_week="mon-fri",
        hour=16,
        minute=5,
        id="essai-jour",
        timezone="Africa/Casablanca",
    )
    # OPCVM ASFIM : rafraîchissement quotidien en fin de journée
    _scheduler.add_job(
        _job_opcvm_asfim,
        "cron",
        day_of_week="mon-fri",
        hour=19,
        minute=15,
        id="opcvm-asfim",
        timezone="Africa/Casablanca",
    )
    _scheduler.start()
    try:
        refresh_market(force=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Premier scrape en échec: %s", exc)
        repli = snapshot_depuis_base()
        if repli:
            market_cache.set(repli)
            logger.info(
                "Cote servie depuis SQLite en attendant un scrape réussi: %s actions",
                len(repli.actions),
            )
