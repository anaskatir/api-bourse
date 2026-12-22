from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import RedirectResponse

from app.analyse import analyse_ticker
from app.backtest import DEFAULT_FEE_PCT, backtest_ticker, scan_backtests, signaux_rsi2_du_jour
from app.config import settings
from app.db import all_history_window, history_coverage, history_for, index_history_for, init_db, snapshot_depuis_base, trading_date_for
from app.indicators import compute_indicators
from app.models import (
    Action,
    AnalyseResponse,
    BacktestResponse,
    BacktestScanResponse,
    EssaiDemarrerBody,
    EssaiEtatResponse,
    HealthResponse,
    IndicateursResponse,
    Indice,
    OpcvmResponse,
    PointHistorique,
    PointIndice,
    PortefeuillePerformance,
    PositionCreate,
    PositionPatch,
    PositionValorisee,
    SignauxJourResponse,
    StrategieBacktest,
    StrategieScan,
    SurvivanteSemaine,
    SurvivantesSemaineResponse,
)
from app.portefeuille import creer as creer_position
from app.portefeuille import lister as lister_positions
from app.portefeuille import modifier as modifier_position
from app.portefeuille import performance as performance_portefeuille
from app.portefeuille import supprimer as supprimer_position
from app import essai as essai_svc
from app import opcvm as opcvm_svc
from app.scheduler import CACHE_TTL_SECONDS, market_cache, refresh_market, start_scheduler
from app.scraper import ScraperError

logging.basicConfig(
    level=getattr(logging, settings.log_level, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    # Servir tout de suite la dernière séance SQLite : le scrape live peut
    # prendre plus de 15 s (timeout du proxy Next) au premier démarrage.
    repli = snapshot_depuis_base()
    if repli is not None and market_cache.peek() is None:
        market_cache.set(repli)
        logger.info("Cote initiale depuis SQLite: %s actions", len(repli.actions))
    if not settings.skip_scheduler:
        start_scheduler()
    yield


app = FastAPI(
    title="Casa Bourse API",
    description=(
        "Cote publique de la Bourse de Casablanca (différé 15 min) et lecture d'indicateurs "
        "techniques sur l'historique local. Usage personnel / éducatif — pas un flux officiel CSE, "
        "pas un conseil d'investissement, pas d'ordre d'achat ou de vente."
    ),
    version="1.2.0",
    lifespan=lifespan,
    docs_url=None if settings.is_production else "/docs",
    redoc_url=None if settings.is_production else "/redoc",
    openapi_url=None if settings.is_production else "/openapi.json",
)


def _snapshot():
    try:
        snap = refresh_market(force=False)
        if snap.actions:
            return snap
    except ScraperError as exc:
        stale = market_cache.peek()
        if stale and stale.actions:
            return stale
        logger.warning("Scrape live indisponible (%s) — tentative de repli SQLite", exc)

    repli = snapshot_depuis_base()
    if repli:
        market_cache.set(repli)
        logger.info("Cote servie depuis SQLite: %s actions", len(repli.actions))
        return repli

    raise HTTPException(
        status_code=502,
        detail="Aucune cote disponible (scrape en échec et base locale vide).",
    )


def _live_action(ticker: str) -> Action | None:
    key = ticker.upper()
    for action in _snapshot().actions:
        if action.ticker == key:
            return action
    return None


def _wafabourse_fallback(source: str | None) -> bool:
    text = (source or "").lower()
    return "wafabourse" in text or "fallback" in text


def _marche_live() -> tuple[set[str], dict[str, float], float | None, date | None]:
    """Cote et MASI du cache, sans forcer un scrape : le portefeuille reste lisible hors séance."""
    snap = market_cache.peek()
    if snap is None:
        try:
            snap = _snapshot()
        except HTTPException:
            snap = None
    if snap is None:
        return set(), {}, None, None
    tickers = {action.ticker for action in snap.actions}
    cours = {action.ticker: action.dernier_cours for action in snap.actions}
    masi = snap.masi.valeur if snap.masi is not None else None
    jour = trading_date_for(snap.scraped_at)
    if jour is None:
        jour = snap.scraped_at.date()
    return tickers, cours, masi, jour


@app.get("/", include_in_schema=False)
def root():
    if settings.is_production:
        return RedirectResponse("/health")
    return RedirectResponse("/docs")


@app.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    snap = market_cache.peek()
    if snap is None:
        try:
            snap = refresh_market(force=False)
        except ScraperError:
            snap = None
    return HealthResponse(
        status="ok" if snap else "unavailable",
        last_scrape_at=snap.scraped_at if snap else None,
        source=snap.source if snap else None,
        actions_count=len(snap.actions) if snap else 0,
        cache_ttl_seconds=CACHE_TTL_SECONDS,
        delay_minutes=15,
        historique=history_coverage(),
    )


@app.get("/actions", response_model=list[Action])
def list_actions() -> list[Action]:
    return _snapshot().actions


@app.get("/actions/{ticker}/historique", response_model=list[PointHistorique])
def get_historique(
    ticker: str,
    date_from: Optional[datetime] = Query(None, alias="from"),
    date_to: Optional[datetime] = Query(None, alias="to"),
) -> list[PointHistorique]:
    points = history_for(ticker, date_from, date_to)
    if not points:
        raise HTTPException(
            status_code=404,
            detail=(
                "Aucun historique quotidien local. Les barres se constituent à chaque scrape "
                "(lun–ven, upsert 1 ligne par séance)."
            ),
        )
    return points


@app.get("/actions/{ticker}/indicateurs", response_model=IndicateursResponse)
def get_indicateurs(ticker: str) -> IndicateursResponse:
    if _live_action(ticker) is None and not history_for(ticker):
        raise HTTPException(status_code=404, detail=f"Ticker {ticker.upper()} introuvable")
    return compute_indicators(ticker)


@app.get("/actions/{ticker}/analyse", response_model=AnalyseResponse)
def get_analyse(ticker: str) -> AnalyseResponse:
    if _live_action(ticker) is None and not history_for(ticker):
        raise HTTPException(status_code=404, detail=f"Ticker {ticker.upper()} introuvable")
    return analyse_ticker(ticker)


@app.get("/actions/{ticker}", response_model=Action)
def get_action(ticker: str) -> Action:
    action = _live_action(ticker)
    if action is None:
        raise HTTPException(status_code=404, detail=f"Ticker {ticker.upper()} introuvable sur la cote")
    return action


@app.get("/signaux/jour", response_model=SignauxJourResponse)
def get_signaux_jour(
    strategie: StrategieScan = Query("rsi2", description="Pour l'instant : rsi2 uniquement"),
) -> SignauxJourResponse:
    """Signaux de la dernière séance (paper trading / essai)."""
    if strategie != "rsi2":
        raise HTTPException(
            status_code=400,
            detail="Seule la stratégie rsi2 est disponible pour les signaux du jour.",
        )
    return signaux_rsi2_du_jour()


@app.get("/essai", response_model=EssaiEtatResponse)
def get_essai() -> EssaiEtatResponse:
    return essai_svc.etat(inclure_termine=True)


@app.post("/essai/demarrer", response_model=EssaiEtatResponse)
def post_essai_demarrer(body: EssaiDemarrerBody) -> EssaiEtatResponse:
    return essai_svc.demarrer(body)


@app.post("/essai/cloturer", response_model=EssaiEtatResponse)
def post_essai_cloturer() -> EssaiEtatResponse:
    return essai_svc.cloturer()


@app.post("/essai/reset")
def post_essai_reset() -> dict:
    return essai_svc.reset()


@app.post("/essai/appliquer", response_model=EssaiEtatResponse)
def post_essai_appliquer() -> EssaiEtatResponse:
    """Force l'application du jour (debug / rattrapage)."""
    out = essai_svc.appliquer_jour(force=True)
    if out is None:
        raise HTTPException(status_code=404, detail="Aucun essai actif")
    return out


@app.get("/backtest/scan", response_model=BacktestScanResponse)
def get_backtest_scan(
    strategie: StrategieScan = Query(..., description="rsi2, rsi2_sma200, connors_pullback, ibs, roc ou donchian"),
    frais_pct: float = Query(
        DEFAULT_FEE_PCT,
        ge=0.3,
        le=0.6,
        description="Frais estimés par transaction, en % (fourchette 0,3–0,6).",
    ),
) -> BacktestScanResponse:
    """Scan synchrone de toutes les actions (cache TTL 5 min)."""
    return scan_backtests(strategie, frais_pct)


@app.get("/backtest/{ticker}", response_model=BacktestResponse)
def get_backtest(
    ticker: str,
    strategie: StrategieBacktest = Query(
        ...,
        description="mm_cross, rsi, ibs, rsi2, rsi2_sma200, connors_pullback, roc ou donchian",
    ),
    frais_pct: float = Query(
        DEFAULT_FEE_PCT,
        ge=0.3,
        le=0.6,
        description="Frais estimés par transaction, en % (fourchette 0,3–0,6).",
    ),
) -> BacktestResponse:
    if _live_action(ticker) is None and not history_for(ticker):
        raise HTTPException(status_code=404, detail=f"Ticker {ticker.upper()} introuvable")
    return backtest_ticker(ticker, strategie, frais_pct)


@app.get("/indices/masi", response_model=Indice)
def get_masi() -> Indice:
    masi = _snapshot().masi
    if masi is None:
        raise HTTPException(status_code=404, detail="MASI indisponible sur ce snapshot")
    return masi


@app.get("/indices/madex", response_model=Indice)
def get_madex() -> Indice:
    snap = _snapshot()
    madex = snap.madex
    if madex is None:
        if _wafabourse_fallback(snap.source):
            raise HTTPException(
                status_code=503,
                detail=(
                    "MADEX indisponible via le fallback WafaBourse. "
                    "Cet indice n'est fourni que lorsque la source BVC (casablanca-bourse.com) "
                    "est accessible."
                ),
            )
        raise HTTPException(status_code=404, detail="MADEX indisponible sur ce snapshot")
    return madex


@app.get("/indices/{code}/historique", response_model=list[PointIndice])
def get_indice_historique(
    code: str,
    date_from: Optional[datetime] = Query(None, alias="from"),
    date_to: Optional[datetime] = Query(None, alias="to"),
) -> list[PointIndice]:
    points = index_history_for(code, date_from, date_to)
    if not points:
        raise HTTPException(
            status_code=404,
            detail=f"Aucun historique local pour l'indice {code.upper()}.",
        )
    return points


@app.post("/portefeuille/positions", response_model=PositionValorisee, status_code=201)
def post_position(body: PositionCreate) -> PositionValorisee:
    tickers, cours, _, _ = _marche_live()
    return creer_position(body, tickers, cours)


@app.get("/portefeuille/positions", response_model=list[PositionValorisee])
def get_positions() -> list[PositionValorisee]:
    _, cours, _, _ = _marche_live()
    return lister_positions(cours)


@app.patch("/portefeuille/positions/{position_id}", response_model=PositionValorisee)
def patch_position(position_id: int, body: PositionPatch) -> PositionValorisee:
    tickers, cours, _, _ = _marche_live()
    return modifier_position(position_id, body, tickers, cours)


@app.delete("/portefeuille/positions/{position_id}", status_code=204)
def delete_position_endpoint(position_id: int) -> None:
    supprimer_position(position_id)


@app.get("/portefeuille/performance", response_model=PortefeuillePerformance)
def get_performance() -> PortefeuillePerformance:
    _, cours, masi, masi_date = _marche_live()
    return performance_portefeuille(cours, masi, masi_date)


@app.get("/opcvm", response_model=OpcvmResponse, tags=["OPCVM"])
def get_opcvm(force: bool = Query(False)):
    try:
        return opcvm_svc.obtenir_opcvm(force_refresh=force)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"OPCVM ASFIM indisponible: {exc}") from exc


@app.get("/marche/survivantes", response_model=SurvivantesSemaineResponse, tags=["Marché"])
def get_survivantes_semaine() -> SurvivantesSemaineResponse:
    """Retourne exclusivement les actions strictement positives sur la semaine (sans repli journalier)."""
    snap = _snapshot()
    if not snap.actions:
        return SurvivantesSemaineResponse()

    latest_day = trading_date_for(snap.scraped_at) or snap.scraped_at.date()
    win_start = latest_day - timedelta(days=7)
    hist_by_ticker = all_history_window(latest_day - timedelta(days=10), latest_day)

    dates_semaine: set[date] = set()
    for pts in hist_by_ticker.values():
        for pt in pts:
            if pt.date >= win_start and pt.cours_cloture > 0:
                dates_semaine.add(pt.date)

    # Historique hebdomadaire insuffisant : aucun repli journalier trompeur
    if len(dates_semaine) < 2:
        return SurvivantesSemaineResponse(
            date_debut=latest_day.isoformat(),
            date_fin=latest_day.isoformat(),
            nb_seances=len(dates_semaine),
            nb_survivantes=0,
            survivantes=[],
        )

    sorted_dates = sorted(dates_semaine)
    d_debut = sorted_dates[0]
    d_fin = sorted_dates[-1]
    weekly_surv: list[SurvivanteSemaine] = []
    for a in snap.actions:
        if a.dernier_cours is None or a.dernier_cours <= 0:
            continue
        pts_all = [
            p
            for p in hist_by_ticker.get(a.ticker.upper(), [])
            if p.cours_cloture > 0 and p.date < latest_day
        ]
        if not pts_all:
            continue
        in_win = [p for p in pts_all if p.date >= win_start]
        ref_bar = in_win[0] if in_win else pts_all[-1]
        p0 = float(ref_bar.cours_cloture)
        if p0 <= 0:
            continue
        perf = round((float(a.dernier_cours) / p0 - 1.0) * 100.0, 2)
        if perf <= 0:
            continue
        weekly_surv.append(
            SurvivanteSemaine(
                ticker=a.ticker,
                nom=a.nom,
                cours=round(float(a.dernier_cours), 2),
                perf_semaine_pct=perf,
                variation_jour_pct=round(float(a.variation_pct), 2) if a.variation_pct is not None else None,
                volume=a.volume,
            )
        )

    weekly_surv.sort(key=lambda x: x.perf_semaine_pct, reverse=True)
    return SurvivantesSemaineResponse(
        date_debut=d_debut.isoformat(),
        date_fin=d_fin.isoformat(),
        nb_seances=len(sorted_dates),
        nb_survivantes=len(weekly_surv),
        survivantes=weekly_surv[:12],
    )


@app.post("/rafraichir")
def post_rafraichir():
    """Scrape immédiat. Désactivé en production (le scheduler s'en charge)."""
    if settings.is_production:
        raise HTTPException(status_code=404, detail="Non disponible en production")
    try:
        snap = refresh_market(force=True)
        return {
            "ok": True,
            "source": snap.source,
            "actions_count": len(snap.actions),
            "scraped_at": snap.scraped_at,
        }
    except ScraperError as exc:
        repli = snapshot_depuis_base()
        if repli:
            market_cache.set(repli)
            return {
                "ok": False,
                "source": repli.source,
                "actions_count": len(repli.actions),
                "erreur": str(exc),
            }
        raise HTTPException(status_code=502, detail=str(exc)) from exc
