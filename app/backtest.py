"""Backtests rétrospectifs de règles simples (sans levier).

Les résultats décrivent ce qui se serait passé sur l'historique local.
Ils ne préjugent pas de l'avenir et ne constituent pas un ordre d'achat/vente.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import date

import pandas as pd

from app.db import all_history_by_ticker, history_for, latest_noms_by_ticker
from app.indicators import (
    MM20_PERIOD,
    MM50_PERIOD,
    RSI_MIN_BARS,
    InsufficientHistoryError,
    bars_to_frame,
    filter_ohlc_frame,
    rsi_wilder,
    sma,
)
from app.models import (
    BacktestResponse,
    BacktestScanItem,
    BacktestScanResponse,
    PointHistorique,
    StrategieBacktest,
    StrategieScan,
)

logger = logging.getLogger(__name__)

# Fourchette observée sur le marché marocain retail : ~0,3 % à 0,6 % TTC par ordre
# (courtage + frais de bourse + TVA, selon l'intermédiaire). Valeur médiane retenue.
DEFAULT_FEE_PCT = 0.45

MM_CROSS_MIN_BARS = MM50_PERIOD + 1
# IBS : besoin de plusieurs séances OHLC pour espérer entrée (<0,2) puis sortie (>0,8).
IBS_MIN_BARS = 5
IBS_ENTRY = 0.2
IBS_EXIT = 0.8

# RSI(2) mean-reversion (QuantifiedStrategies variante A) — Close only, pas de High/Low.
RSI2_PERIOD = 2
RSI2_ENTRY = 10.0
RSI2_EXIT = 60.0
# Absolu calcul = period+1 = 3 ; 15 séances ≈ marge pour quelques swings d'entrée/sortie.
RSI2_MIN_BARS = 15
RSI2_MIN_TRADES_WARN = 5

ROC_PERIOD = 20
ROC_MIN_BARS = ROC_PERIOD + 1

DONCHIAN_ENTRY_PERIOD = 20
DONCHIAN_EXIT_PERIOD = 10
DONCHIAN_MIN_BARS = DONCHIAN_ENTRY_PERIOD + 1

# ROC(20) momentum et Donchian(20/10) breakout — Close only.
ROC_PERIOD = 20
ROC_MIN_BARS = ROC_PERIOD + 1  # 21
DONCHIAN_ENTRY = 20
DONCHIAN_EXIT = 10
DONCHIAN_MIN_BARS = DONCHIAN_ENTRY + 1  # 21

SCAN_CACHE_TTL_SECONDS = 300
_scan_cache_lock = threading.Lock()
_scan_cache: dict[tuple[str, float], tuple[float, BacktestScanResponse]] = {}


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
    # Trades soldés (y compris clôture forcée en fin de période)
    win_rate_pct: float | None
    duree_moyenne_seances: float | None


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


def compute_ibs(close: pd.Series, high: pd.Series, low: pd.Series) -> pd.Series:
    """IBS = (Close - Low) / (High - Low). NaN si High == Low (dénominateur nul)."""
    rng = high.astype(float) - low.astype(float)
    ibs = (close.astype(float) - low.astype(float)) / rng
    return ibs.where(rng > 0.0)


def detect_ibs_levels(
    ibs: pd.Series,
    entry: float = IBS_ENTRY,
    exit_: float = IBS_EXIT,
) -> list[TradeSignal]:
    """Long si IBS < entry à la clôture ; sortie si IBS > exit_ à une clôture ultérieure."""
    signals: list[TradeSignal] = []
    for i in range(len(ibs)):
        val = ibs.iloc[i]
        if pd.isna(val):
            continue
        current = float(val)
        if current < entry:
            signals.append(TradeSignal(i, "entree"))
        elif current > exit_:
            signals.append(TradeSignal(i, "sortie"))
    return signals


def detect_rsi2_levels(
    rsi: pd.Series,
    entry: float = RSI2_ENTRY,
    exit_: float = RSI2_EXIT,
) -> list[TradeSignal]:
    """Long si RSI(2) < entry à la clôture ; sortie si RSI(2) > exit_ plus tard."""
    signals: list[TradeSignal] = []
    for i in range(len(rsi)):
        val = rsi.iloc[i]
        if pd.isna(val):
            continue
        current = float(val)
        if current < entry:
            signals.append(TradeSignal(i, "entree"))
        elif current > exit_:
            signals.append(TradeSignal(i, "sortie"))
    return signals


def detect_roc_momentum(close: pd.Series, period: int = ROC_PERIOD) -> list[TradeSignal]:
    """Entrée si Close[i] > Close[i-period] ; sortie si Close[i] <= Close[i-period]."""
    signals: list[TradeSignal] = []
    for i in range(period, len(close)):
        c = float(close.iloc[i])
        ref = float(close.iloc[i - period])
        if c > ref:
            signals.append(TradeSignal(i, "entree"))
        else:
            signals.append(TradeSignal(i, "sortie"))
    return signals


def detect_donchian_breakout(
    close: pd.Series,
    entry_lookback: int = DONCHIAN_ENTRY,
    exit_lookback: int = DONCHIAN_EXIT,
) -> list[TradeSignal]:
    """Breakout Close-only : entrée > max(Close des N séances préc.), sortie < min(M préc.).

    Jour J exclu des fenêtres. Si entrée et sortie le même jour → priorité sortie.
    """
    signals: list[TradeSignal] = []
    start = max(entry_lookback, exit_lookback)
    for i in range(start, len(close)):
        c = float(close.iloc[i])
        canal_haut = float(close.iloc[i - entry_lookback : i].max())
        canal_bas = float(close.iloc[i - exit_lookback : i].min())
        entree = c > canal_haut
        sortie = c < canal_bas
        if sortie:
            signals.append(TradeSignal(i, "sortie"))
        elif entree:
            signals.append(TradeSignal(i, "entree"))
    return signals


def _ibs_insufficient_message(have: int, need: int = IBS_MIN_BARS) -> str:
    still = max(0, need - have)
    return (
        f"historique insuffisant pour IBS : {have} barre(s) OHLC valide(s) "
        f"(plus_haut et plus_bas non NULL), encore {still} jour(s) nécessaires "
        f"pour évaluer quelques trades"
    )


def _rsi2_low_trades_message(n_entrees: int) -> str:
    return (
        f"peu de trades générés ({n_entrees} entrée(s)) : "
        f"échantillon trop faible pour une significativité statistique "
        f"(seuil indicatif : {RSI2_MIN_TRADES_WARN} entrées)"
    )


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
    entry_index: int | None = None
    cash_before_entry = 0.0
    wins = 0
    durees: list[int] = []

    def _cloturer(i: int, price: float) -> None:
        nonlocal cash, shares, in_position, n_sorties, wins, entry_index
        cash = shares * price * (1.0 - fee)
        shares = 0.0
        in_position = False
        n_sorties += 1
        if entry_index is not None:
            durees.append(i - entry_index)
            if cash > cash_before_entry:
                wins += 1
            entry_index = None

    for i in range(len(close)):
        price = float(close.iloc[i])
        kind = by_index.get(i)
        if kind == "entree" and not in_position:
            cash_before_entry = cash
            cash *= 1.0 - fee
            shares = cash / price
            cash = 0.0
            in_position = True
            entry_index = i
            n_entrees += 1
        elif kind == "sortie" and in_position:
            _cloturer(i, price)

    if in_position:
        _cloturer(len(close) - 1, float(close.iloc[-1]))
    strat_pct = (cash - 1.0) * 100.0

    first = float(close.iloc[0])
    last = float(close.iloc[-1])
    bh_cash = (1.0 * (1.0 - fee) / first) * last * (1.0 - fee)
    bh_pct = (bh_cash - 1.0) * 100.0

    n_trades = len(durees)
    win_rate = round(100.0 * wins / n_trades, 4) if n_trades else None
    duree_moy = round(sum(durees) / n_trades, 4) if n_trades else None

    return BacktestResult(
        n_signaux=len(signals),
        n_entrees=n_entrees,
        n_sorties=n_sorties,
        performance_strategie_pct=round(strat_pct, 4),
        performance_buy_and_hold_pct=round(bh_pct, 4),
        n_seances=len(close),
        periode_debut=dates.iloc[0],
        periode_fin=dates.iloc[-1],
        win_rate_pct=win_rate,
        duree_moyenne_seances=duree_moy,
    )


def run_backtest(
    close: pd.Series,
    dates: pd.Series,
    strategie: StrategieBacktest,
    frais_pct: float = DEFAULT_FEE_PCT,
    high: pd.Series | None = None,
    low: pd.Series | None = None,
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
    elif strategie == "ibs":
        if high is None or low is None:
            raise ValueError("IBS requiert les séries high et low")
        if n < IBS_MIN_BARS:
            raise InsufficientHistoryError("IBS", n, IBS_MIN_BARS)
        ibs = compute_ibs(close, high, low)
        signals = detect_ibs_levels(ibs)
    elif strategie == "rsi2":
        # Close only — les barres sans High/Low restent utilisables.
        if n < RSI2_MIN_BARS:
            raise InsufficientHistoryError("RSI(2)", n, RSI2_MIN_BARS)
        rsi = rsi_wilder(close, period=RSI2_PERIOD)
        signals = detect_rsi2_levels(rsi)
    elif strategie == "roc":
        if n < ROC_MIN_BARS:
            raise InsufficientHistoryError("ROC(20)", n, ROC_MIN_BARS)
        signals = detect_roc_momentum(close)
    elif strategie == "donchian":
        if n < DONCHIAN_MIN_BARS:
            raise InsufficientHistoryError("Donchian(20/10)", n, DONCHIAN_MIN_BARS)
        signals = detect_donchian_breakout(close)
    else:
        raise ValueError(f"stratégie inconnue: {strategie}")
    return apply_signals(close, dates, signals, frais_pct)


def backtest_from_points(
    ticker: str,
    points: list[PointHistorique],
    strategie: StrategieBacktest,
    frais_pct: float = DEFAULT_FEE_PCT,
) -> BacktestResponse:
    """Backtest sur une série de points déjà chargés (réutilisé par le scan)."""
    key = ticker.upper()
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

    if strategie == "ibs":
        ohlc = filter_ohlc_frame(frame)
        n_ohlc = len(ohlc)
        if n_ohlc < IBS_MIN_BARS:
            return BacktestResponse(
                ticker=key,
                strategie=strategie,
                disponible=False,
                n_seances=n_ohlc,
                periode_debut=ohlc["date"].iloc[0] if n_ohlc else None,
                periode_fin=ohlc["date"].iloc[-1] if n_ohlc else None,
                frais_par_transaction_pct=frais_pct,
                message=_ibs_insufficient_message(n_ohlc),
            )
        frame = ohlc

    try:
        result = run_backtest(
            frame["close"],
            frame["date"],
            strategie,
            frais_pct,
            high=frame["high"] if strategie == "ibs" else None,
            low=frame["low"] if strategie == "ibs" else None,
        )
    except InsufficientHistoryError as exc:
        msg = _ibs_insufficient_message(len(frame)) if strategie == "ibs" else str(exc)
        return BacktestResponse(
            ticker=key,
            strategie=strategie,
            disponible=False,
            n_seances=len(frame),
            periode_debut=frame["date"].iloc[0],
            periode_fin=frame["date"].iloc[-1],
            frais_par_transaction_pct=frais_pct,
            message=msg,
        )

    low_trades_msg = None
    if result.n_entrees < RSI2_MIN_TRADES_WARN:
        if strategie in ("rsi2", "roc", "donchian", "ibs"):
            low_trades_msg = (
                f"peu de trades générés ({result.n_entrees} entrée(s)) : "
                f"échantillon trop faible pour une significativité statistique "
                f"(seuil indicatif : {RSI2_MIN_TRADES_WARN} entrées)"
            )
            if strategie == "rsi2":
                low_trades_msg = _rsi2_low_trades_message(result.n_entrees)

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
        win_rate_pct=result.win_rate_pct,
        duree_moyenne_seances=result.duree_moyenne_seances,
        frais_par_transaction_pct=frais_pct,
        message=low_trades_msg,
    )


def backtest_ticker(
    ticker: str,
    strategie: StrategieBacktest,
    frais_pct: float = DEFAULT_FEE_PCT,
) -> BacktestResponse:
    """Exécute le backtest sur l'historique SQLite du ticker."""
    return backtest_from_points(ticker, history_for(ticker), strategie, frais_pct)


def _scan_item_from_response(
    resp: BacktestResponse,
    *,
    nom: str,
    strategie: StrategieScan,
) -> BacktestScanItem:
    strat_pct = resp.performance_strategie_pct
    bh_pct = resp.performance_buy_and_hold_pct
    ecart = None
    if strat_pct is not None and bh_pct is not None:
        ecart = round(strat_pct - bh_pct, 4)
    peu = bool(
        resp.disponible
        and (
            (resp.n_entrees is not None and resp.n_entrees < RSI2_MIN_TRADES_WARN)
            or (resp.message and "significativité" in resp.message)
        )
    )
    return BacktestScanItem(
        ticker=resp.ticker,
        nom=nom,
        strategie=strategie,
        disponible=resp.disponible,
        n_seances=resp.n_seances,
        periode_debut=resp.periode_debut,
        periode_fin=resp.periode_fin,
        n_signaux=resp.n_signaux,
        n_entrees=resp.n_entrees,
        n_sorties=resp.n_sorties,
        performance_strategie_pct=strat_pct,
        performance_buy_and_hold_pct=bh_pct,
        ecart_pct=ecart,
        win_rate_pct=resp.win_rate_pct,
        duree_moyenne_seances=resp.duree_moyenne_seances,
        frais_par_transaction_pct=resp.frais_par_transaction_pct,
        message=resp.message,
        peu_significatif=peu,
    )


def clear_scan_cache() -> None:
    with _scan_cache_lock:
        _scan_cache.clear()


def scan_backtests(
    strategie: StrategieScan,
    frais_pct: float = DEFAULT_FEE_PCT,
) -> BacktestScanResponse:
    """Backtest de toutes les actions (1 requête SQL + boucle). Cache TTL 5 min."""
    cache_key = (strategie, float(frais_pct))
    now = time.time()
    with _scan_cache_lock:
        hit = _scan_cache.get(cache_key)
        if hit is not None:
            ts, cached = hit
            if now - ts <= SCAN_CACHE_TTL_SECONDS:
                return cached.model_copy(update={"depuis_cache": True})

    t0 = time.perf_counter()
    by_ticker = all_history_by_ticker()
    noms = latest_noms_by_ticker()
    items: list[BacktestScanItem] = []
    for ticker, points in by_ticker.items():
        resp = backtest_from_points(ticker, points, strategie, frais_pct)
        items.append(
            _scan_item_from_response(
                resp,
                nom=noms.get(ticker, ticker),
                strategie=strategie,
            )
        )

    disponibles = [i for i in items if i.disponible]
    indisponibles = [i for i in items if not i.disponible]
    disponibles.sort(
        key=lambda i: (i.performance_strategie_pct is not None, i.performance_strategie_pct or 0.0),
        reverse=True,
    )
    # Indisponibles en bas, triés par ticker (pas dans le classement perf)
    indisponibles.sort(key=lambda i: i.ticker)
    ordered = disponibles + indisponibles
    duree_ms = int((time.perf_counter() - t0) * 1000)

    payload = BacktestScanResponse(
        strategie=strategie,
        frais_par_transaction_pct=frais_pct,
        n_tickers=len(ordered),
        n_disponibles=len(disponibles),
        n_indisponibles=len(indisponibles),
        duree_ms=duree_ms,
        depuis_cache=False,
        resultats=ordered,
    )
    with _scan_cache_lock:
        _scan_cache[cache_key] = (time.time(), payload)
    logger.info(
        "Scan %s: %s tickers (%s dispo) en %s ms",
        strategie,
        payload.n_tickers,
        payload.n_disponibles,
        duree_ms,
    )
    return payload
