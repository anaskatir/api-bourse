"""Backtests rétrospectifs de règles simples (sans levier).

Les résultats décrivent ce qui se serait passé sur l'historique local.
Ils ne préjugent pas de l'avenir et ne constituent pas un ordre d'achat/vente.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date

import pandas as pd

from app.db import history_for
from app.indicators import (
    MM20_PERIOD,
    MM50_PERIOD,
    RSI_MIN_BARS,
    InsufficientHistoryError,
    bars_to_frame,
    rsi_wilder,
    sma,
)
from app.models import BacktestResponse, StrategieBacktest

logger = logging.getLogger(__name__)

# Fourchette observée sur le marché marocain retail : ~0,3 % à 0,6 % TTC par ordre
# (courtage + frais de bourse + TVA, selon l'intermédiaire). Valeur médiane retenue.
DEFAULT_FEE_PCT = 0.45

MM_CROSS_MIN_BARS = MM50_PERIOD + 1


@dataclass(frozen=True)
class TradeSignal:
    index: int
    kind: str  # "entree" | "sortie" — vocabulaire de simulation, pas une reco


@dataclass(frozen=True)
class BacktestResult:
    n_signaux: int
    n_entrees: int
    n_sorties: int
    performance_strategie_pct: float
    performance_buy_and_hold_pct: float
    n_seances: int
    periode_debut: date
    periode_fin: date


def detect_mm_cross(mm20: pd.Series, mm50: pd.Series) -> list[TradeSignal]:
    """Entrée si MM20 croise MM50 vers le haut ; sortie si croisement vers le bas."""
    signals: list[TradeSignal] = []
    prev_above: bool | None = None
    for i in range(len(mm20)):
        a = mm20.iloc[i]
        b = mm50.iloc[i]
        if pd.isna(a) or pd.isna(b):
            continue
        above = float(a) > float(b)
        if prev_above is None:
            prev_above = above
            continue
        if above and not prev_above:
            signals.append(TradeSignal(i, "entree"))
        elif not above and prev_above:
            signals.append(TradeSignal(i, "sortie"))
        prev_above = above
    return signals


def detect_rsi_extremes(rsi: pd.Series, low: float = 30.0, high: float = 70.0) -> list[TradeSignal]:
    """Entrée quand le RSI passe sous `low` ; sortie quand il passe au-dessus de `high`."""
    signals: list[TradeSignal] = []
    prev: float | None = None
    for i in range(len(rsi)):
        val = rsi.iloc[i]
        if pd.isna(val):
            continue
        current = float(val)
        if prev is not None:
            if prev >= low and current < low:
                signals.append(TradeSignal(i, "entree"))
            elif prev <= high and current > high:
                signals.append(TradeSignal(i, "sortie"))
        prev = current
    return signals


def apply_signals(
    close: pd.Series,
    dates: pd.Series,
    signals: list[TradeSignal],
    frais_pct: float,
) -> BacktestResult:
    """Long-only, tout investi ou 100 % cash. Frais prélevés à chaque entrée et sortie."""
    fee = frais_pct / 100.0
    cash = 1.0
    shares = 0.0
    in_position = False
    n_entrees = 0
    n_sorties = 0
    by_index = {s.index: s.kind for s in signals}

    for i in range(len(close)):
        price = float(close.iloc[i])
        kind = by_index.get(i)
        if kind == "entree" and not in_position:
            cash *= 1.0 - fee
            shares = cash / price
            cash = 0.0
            in_position = True
            n_entrees += 1
        elif kind == "sortie" and in_position:
            cash = shares * price * (1.0 - fee)
            shares = 0.0
            in_position = False
            n_sorties += 1

    last = float(close.iloc[-1])
    if in_position:
        cash = shares * last * (1.0 - fee)
        n_sorties += 1
    strat_pct = (cash - 1.0) * 100.0

    first = float(close.iloc[0])
    bh_cash = (1.0 * (1.0 - fee) / first) * last * (1.0 - fee)
    bh_pct = (bh_cash - 1.0) * 100.0

    return BacktestResult(
        n_signaux=len(signals),
        n_entrees=n_entrees,
        n_sorties=n_sorties,
        performance_strategie_pct=round(strat_pct, 4),
        performance_buy_and_hold_pct=round(bh_pct, 4),
        n_seances=len(close),
        periode_debut=dates.iloc[0],
        periode_fin=dates.iloc[-1],
    )


def run_backtest(
    close: pd.Series,
    dates: pd.Series,
    strategie: StrategieBacktest,
    frais_pct: float = DEFAULT_FEE_PCT,
) -> BacktestResult:
    n = len(close)
    if strategie == "mm_cross":
        if n < MM_CROSS_MIN_BARS:
            raise InsufficientHistoryError("mm_cross", n, MM_CROSS_MIN_BARS)
        mm20 = sma(close, MM20_PERIOD)
        mm50 = sma(close, MM50_PERIOD)
        signals = detect_mm_cross(mm20, mm50)
    elif strategie == "rsi":
        if n < RSI_MIN_BARS:
            raise InsufficientHistoryError("RSI", n, RSI_MIN_BARS)
        rsi = rsi_wilder(close)
        signals = detect_rsi_extremes(rsi)
    else:
        raise ValueError(f"stratégie inconnue: {strategie}")
    return apply_signals(close, dates, signals, frais_pct)


def backtest_ticker(
    ticker: str,
    strategie: StrategieBacktest,
    frais_pct: float = DEFAULT_FEE_PCT,
) -> BacktestResponse:
    """Exécute le backtest sur l'historique SQLite du ticker."""
    key = ticker.upper()
    points = history_for(key)
    frame = bars_to_frame(points)
    n = len(frame)
    if n == 0:
        return BacktestResponse(
            ticker=key,
            strategie=strategie,
            disponible=False,
            n_seances=0,
            frais_par_transaction_pct=frais_pct,
            message="Aucun historique local pour ce ticker.",
        )
    try:
        result = run_backtest(frame["close"], frame["date"], strategie, frais_pct)
    except InsufficientHistoryError as exc:
        logger.info("Backtest %s %s: %s", key, strategie, exc)
        return BacktestResponse(
            ticker=key,
            strategie=strategie,
            disponible=False,
            n_seances=n,
            periode_debut=frame["date"].iloc[0],
            periode_fin=frame["date"].iloc[-1],
            frais_par_transaction_pct=frais_pct,
            message=str(exc),
        )
    return BacktestResponse(
        ticker=key,
        strategie=strategie,
        disponible=True,
        n_seances=result.n_seances,
        periode_debut=result.periode_debut,
        periode_fin=result.periode_fin,
        n_signaux=result.n_signaux,
        n_entrees=result.n_entrees,
        n_sorties=result.n_sorties,
        performance_strategie_pct=result.performance_strategie_pct,
        performance_buy_and_hold_pct=result.performance_buy_and_hold_pct,
        frais_par_transaction_pct=frais_pct,
    )
