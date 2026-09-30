"""Analyse factuelle (états, pas de recommandation)."""

from __future__ import annotations

from app.backtest import backtest_ticker
from app.db import history_for
from app.indicators import compute_indicators
from app.models import AnalyseResponse, RsiZone, Tendance


def _tendance(mm20: float | None, mm50: float | None) -> Tendance | None:
    if mm20 is None or mm50 is None:
        return None
    if mm20 > mm50:
        return "haussière"
    if mm20 < mm50:
        return "baissière"
    return "neutre"


def _rsi_zone(rsi: float | None) -> RsiZone | None:
    if rsi is None:
        return None
    if rsi < 30:
        return "survente"
    if rsi > 70:
        return "surachat"
    return "neutre"


def analyse_ticker(ticker: str) -> AnalyseResponse:
    """État descriptif du titre : tendance MM, zone RSI, volume relatif.

    Aucun champ de type acheter / vendre.
    """
    key = ticker.upper()
    points = history_for(key)
    indicateurs = compute_indicators(key)
    last_close = points[-1].cours_cloture if points else None
    mm_ok = backtest_ticker(key, "mm_cross").disponible
    rsi_ok = backtest_ticker(key, "rsi").disponible
    ibs_ok = backtest_ticker(key, "ibs").disponible
    rsi2_ok = backtest_ticker(key, "rsi2").disponible
    return AnalyseResponse(
        ticker=key,
        cours_actuel=last_close,
        tendance=_tendance(indicateurs.mm20, indicateurs.mm50),
        rsi=indicateurs.rsi,
        rsi_zone=_rsi_zone(indicateurs.rsi),
        volume_relatif=indicateurs.volume_relatif,
        backtest_disponible=mm_ok or rsi_ok or ibs_ok or rsi2_ok,
        message=indicateurs.message,
    )
