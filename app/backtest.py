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

from app.db import history_for, latest_noms_by_ticker, load_scan_rows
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
    SignalJourItem,
    SignauxJourResponse,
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

# #3C : même RSI(2), entrée seulement si Close > SMA200, et seulement sur un segment continu.
SMA200_PERIOD = 200
SMA200_MAX_GAP_DAYS = 10
# Connors pullback : même entrée que RSI(2)+SMA200, sortie quand Close > SMA10.
SMA10_PERIOD = 10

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


def _as_date(value: object) -> date:
    return pd.Timestamp(value).date()


def contiguous_spans(dates: pd.Series, max_gap_days: int = SMA200_MAX_GAP_DAYS) -> list[tuple[int, int]]:
    """Intervalles inclusifs de séances séparées d'au plus `max_gap_days` jours de calendrier."""
    n = len(dates)
    if n == 0:
        return []
    spans: list[tuple[int, int]] = []
    start = 0
    for i in range(1, n):
        gap = (_as_date(dates.iloc[i]) - _as_date(dates.iloc[i - 1])).days
        if gap > max_gap_days:
            spans.append((start, i - 1))
            start = i
    spans.append((start, n - 1))
    return spans


def detect_rsi2_sma200(close: pd.Series) -> list[TradeSignal]:
    """RSI(2) < 10 et Close > SMA200 pour entrer ; RSI(2) > 60 pour sortir.

    La SMA200 ne filtre que l'entrée. Avant la 200e séance du segment, aucune entrée.
    """
    rsi = rsi_wilder(close, period=RSI2_PERIOD)
    moyenne = sma(close, SMA200_PERIOD)
    signals: list[TradeSignal] = []
    for i in range(len(close)):
        rv = rsi.iloc[i]
        if pd.isna(rv):
            continue
        current = float(rv)
        if current > RSI2_EXIT:
            signals.append(TradeSignal(i, "sortie"))
            continue
        mv = moyenne.iloc[i]
        if current < RSI2_ENTRY and not pd.isna(mv) and float(close.iloc[i]) > float(mv):
            signals.append(TradeSignal(i, "entree"))
    return signals


def detect_connors_pullback(close: pd.Series) -> list[TradeSignal]:
    """Entrée si RSI(2) < 10 et Close > SMA200. Sortie si Close > SMA10.

    La sortie est évaluée à partir de la séance suivante. Une entrée déjà
    au-dessus de la SMA10 ne se revend pas au même cours.
    """
    rsi = rsi_wilder(close, period=RSI2_PERIOD)
    lente = sma(close, SMA200_PERIOD)
    courte = sma(close, SMA10_PERIOD)
    signals: list[TradeSignal] = []
    in_position = False
    for i in range(len(close)):
        prix = float(close.iloc[i])
        ma10 = courte.iloc[i]
        if in_position:
            if not pd.isna(ma10) and prix > float(ma10):
                signals.append(TradeSignal(i, "sortie"))
                in_position = False
            continue
        rv = rsi.iloc[i]
        ma200 = lente.iloc[i]
        if pd.isna(rv) or pd.isna(ma200):
            continue
        if float(rv) < RSI2_ENTRY and prix > float(ma200):
            signals.append(TradeSignal(i, "entree"))
            in_position = True
    return signals


def sma200_insufficient_message(have: int) -> str:
    return f"historique insuffisant pour SMA200 : {have}/200 séances"


def sma200_recent_excluded_message(
    periode_fin: date,
    recent_debut: date,
    recent_fin: date,
    recent_n: int,
) -> str:
    return (
        f"Résultat basé sur les données jusqu'au {periode_fin.isoformat()}, "
        f"la période récente ({recent_debut.isoformat()} → {recent_fin.isoformat()}, "
        f"{recent_n} séances) n'est pas encore incluse faute d'historique continu "
        f"suffisant pour SMA200 ({recent_n}/200)."
    )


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


# Essai 2.0 — fenêtres de 3 ans, même découpage que l'audit du scanner.
FENETRES_ESSAI20: list[tuple[str, date, date]] = [
    ("2012-2014", date(2012, 1, 1), date(2014, 12, 31)),
    ("2015-2017", date(2015, 1, 1), date(2017, 12, 31)),
    ("2018-2020", date(2018, 1, 1), date(2020, 12, 31)),
    ("2021-2023", date(2021, 1, 1), date(2023, 12, 31)),
    ("2024-2026", date(2024, 1, 1), date(2026, 12, 31)),
]
ESSAI20_FENETRE_RECENTE = "2024-2026"
ESSAI20_MIN_CAGR = 0.10
ESSAI20_MIN_ECART_PTS = 10.0
ESSAI20_MIN_FENETRES_ANCIENNES = 2
ESSAI20_MIN_SEANCES_RECENTES = 60


@dataclass(frozen=True)
class FenetreRsi2:
    nom: str
    vide: bool
    debut: date | None
    fin: date | None
    barres: int
    strat_pct: float | None
    cours_pct: float | None
    multiple: float | None
    cagr: float | None


def fenetres_rsi2(
    close: pd.Series,
    dates: pd.Series,
    frais_pct: float = DEFAULT_FEE_PCT,
) -> list[FenetreRsi2]:
    """Découpe le capital continu du RSI(2) en fenêtres civiles de 3 ans.

    Le produit des multiples retrouve la performance du backtest complet.
    """
    n = len(close)
    if n == 0:
        return [
            FenetreRsi2(nom, True, None, None, 0, None, None, None, None)
            for nom, _, _ in FENETRES_ESSAI20
        ]
    fee = frais_pct / 100.0
    rsi = rsi_wilder(close, period=RSI2_PERIOD)
    by_index = {s.index: s.kind for s in detect_rsi2_levels(rsi)}
    cash = 1.0
    shares = 0.0
    in_pos = False
    mtm: list[float] = []
    for i in range(n):
        price = float(close.iloc[i])
        kind = by_index.get(i)
        if kind == "entree" and not in_pos:
            cash *= 1.0 - fee
            shares = cash / price
            cash = 0.0
            in_pos = True
        elif kind == "sortie" and in_pos:
            cash = shares * price * (1.0 - fee)
            shares = 0.0
            in_pos = False
        mtm.append(shares * price * (1.0 - fee) if in_pos else cash)
    if in_pos:
        price = float(close.iloc[-1])
        cash = shares * price * (1.0 - fee)
        mtm[-1] = cash

    prev_eq = 1.0
    out: list[FenetreRsi2] = []
    parsed = [_as_date(d) for d in dates]
    for nom, debut_f, fin_f in FENETRES_ESSAI20:
        inside = [i for i, d in enumerate(parsed) if debut_f <= d <= fin_f]
        if not inside:
            out.append(FenetreRsi2(nom, True, None, None, 0, None, None, None, None))
            continue
        end = inside[-1]
        end_eq = mtm[end]
        end_px = float(close.iloc[end])
        before = [i for i, d in enumerate(parsed) if d < debut_f]
        if before:
            start_px = float(close.iloc[before[-1]])
            cours = end_px / start_px - 1.0
        else:
            cours = end_px / float(close.iloc[inside[0]]) - 1.0
        multiple = end_eq / prev_eq if prev_eq else 1.0
        annees = (parsed[end] - parsed[inside[0]]).days / 365.25
        cagr = multiple ** (1.0 / annees) - 1.0 if annees > 0 and multiple > 0 else None
        out.append(
            FenetreRsi2(
                nom=nom,
                vide=False,
                debut=parsed[inside[0]],
                fin=parsed[end],
                barres=len(inside),
                strat_pct=round((multiple - 1.0) * 100.0, 2),
                cours_pct=round(cours * 100.0, 2),
                multiple=round(multiple, 3),
                cagr=cagr,
            )
        )
        prev_eq = end_eq
    return out


def eligibilite_essai20(fenetres: list[FenetreRsi2]) -> tuple[bool, str]:
    """Vrai si la fenêtre 2024-2026 reste solide et n'est pas le seul historique positif."""
    recent = next((f for f in fenetres if f.nom == ESSAI20_FENETRE_RECENTE), None)
    if (
        recent is None
        or recent.vide
        or recent.cagr is None
        or recent.strat_pct is None
        or recent.cours_pct is None
    ):
        return False, "pas de fenêtre 2024-2026 exploitable"
    if recent.barres < ESSAI20_MIN_SEANCES_RECENTES:
        return False, f"fenêtre 2024-2026 trop courte ({recent.barres} séances)"
    cagr_pct = recent.cagr * 100.0
    ecart = recent.strat_pct - recent.cours_pct
    anciennes = [
        f
        for f in fenetres
        if f.nom != ESSAI20_FENETRE_RECENTE and not f.vide and f.strat_pct is not None and f.strat_pct > 0
    ]
    detail = (
        f"2024-2026 {cagr_pct:.1f} %/an, écart vs cours {ecart:.1f} pts, "
        f"{len(anciennes)} fenêtre(s) ancienne(s) positive(s)"
    )
    if (
        cagr_pct + 1e-9 < ESSAI20_MIN_CAGR * 100.0
        or ecart + 1e-9 < ESSAI20_MIN_ECART_PTS
        or len(anciennes) < ESSAI20_MIN_FENETRES_ANCIENNES
    ):
        return False, (
            f"{detail} (seuils : {ESSAI20_MIN_CAGR * 100:.0f} %/an, "
            f"{ESSAI20_MIN_ECART_PTS:.0f} pts, {ESSAI20_MIN_FENETRES_ANCIENNES} fenêtres)"
        )
    return True, detail


def _combine_segment_results(parts: list[BacktestResult]) -> BacktestResult:
    """Enchaîne des segments indépendants (pas de position gardée à travers un trou)."""
    equity = 1.0
    bh = 1.0
    entrees = 0
    sorties = 0
    signaux = 0
    seances = 0
    win_weight = 0.0
    duree_weight = 0.0
    trades = 0
    for part in parts:
        equity *= 1.0 + part.performance_strategie_pct / 100.0
        bh *= 1.0 + part.performance_buy_and_hold_pct / 100.0
        entrees += part.n_entrees
        sorties += part.n_sorties
        signaux += part.n_signaux
        seances += part.n_seances
        if part.win_rate_pct is not None and part.n_entrees:
            win_weight += part.win_rate_pct * part.n_entrees
            trades += part.n_entrees
        if part.duree_moyenne_seances is not None and part.n_entrees:
            duree_weight += part.duree_moyenne_seances * part.n_entrees
    return BacktestResult(
        n_signaux=signaux,
        n_entrees=entrees,
        n_sorties=sorties,
        performance_strategie_pct=round((equity - 1.0) * 100.0, 4),
        performance_buy_and_hold_pct=round((bh - 1.0) * 100.0, 4),
        n_seances=seances,
        periode_debut=parts[0].periode_debut,
        periode_fin=parts[-1].periode_fin,
        win_rate_pct=round(win_weight / trades, 4) if trades else None,
        duree_moyenne_seances=round(duree_weight / trades, 4) if trades else None,
    )


def run_rsi2_sma200(
    close: pd.Series,
    dates: pd.Series,
    frais_pct: float = DEFAULT_FEE_PCT,
) -> tuple[BacktestResult, str | None]:
    """RSI(2)+SMA200 sur chaque segment continu d'au moins 200 séances."""
    spans = contiguous_spans(dates)
    eligible = [span for span in spans if span[1] - span[0] + 1 >= SMA200_PERIOD]
    if not eligible:
        have = max((span[1] - span[0] + 1 for span in spans), default=0)
        raise InsufficientHistoryError("SMA200", have, SMA200_PERIOD)

    parts: list[BacktestResult] = []
    for start, end in eligible:
        sl_close = close.iloc[start : end + 1].reset_index(drop=True)
        sl_dates = dates.iloc[start : end + 1].reset_index(drop=True)
        parts.append(run_backtest(sl_close, sl_dates, "rsi2_sma200", frais_pct))

    result = parts[0] if len(parts) == 1 else _combine_segment_results(parts)
    message = None
    last_start, last_end = spans[-1]
    last_len = last_end - last_start + 1
    if (last_start, last_end) not in eligible:
        message = sma200_recent_excluded_message(
            result.periode_fin,
            _as_date(dates.iloc[last_start]),
            _as_date(dates.iloc[last_end]),
            last_len,
        )
    return result, message


def run_connors_pullback(
    close: pd.Series,
    dates: pd.Series,
    frais_pct: float = DEFAULT_FEE_PCT,
) -> tuple[BacktestResult, str | None]:
    """Connors sur chaque segment continu d'au moins 200 séances. Même trou que SMA200."""
    spans = contiguous_spans(dates)
    eligible = [span for span in spans if span[1] - span[0] + 1 >= SMA200_PERIOD]
    if not eligible:
        have = max((span[1] - span[0] + 1 for span in spans), default=0)
        raise InsufficientHistoryError("SMA200", have, SMA200_PERIOD)

    parts: list[BacktestResult] = []
    for start, end in eligible:
        sl_close = close.iloc[start : end + 1].reset_index(drop=True)
        sl_dates = dates.iloc[start : end + 1].reset_index(drop=True)
        parts.append(run_backtest(sl_close, sl_dates, "connors_pullback", frais_pct))

    result = parts[0] if len(parts) == 1 else _combine_segment_results(parts)
    message = None
    last_start, last_end = spans[-1]
    last_len = last_end - last_start + 1
    if (last_start, last_end) not in eligible:
        message = sma200_recent_excluded_message(
            result.periode_fin,
            _as_date(dates.iloc[last_start]),
            _as_date(dates.iloc[last_end]),
            last_len,
        )
    return result, message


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
    elif strategie == "rsi2_sma200":
        if n < SMA200_PERIOD:
            raise InsufficientHistoryError("SMA200", n, SMA200_PERIOD)
        signals = detect_rsi2_sma200(close)
    elif strategie == "connors_pullback":
        if n < SMA200_PERIOD:
            raise InsufficientHistoryError("SMA200", n, SMA200_PERIOD)
        signals = detect_connors_pullback(close)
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


def backtest_frame(
    ticker: str,
    frame: pd.DataFrame,
    strategie: StrategieBacktest,
    frais_pct: float = DEFAULT_FEE_PCT,
) -> BacktestResponse:
    """Backtest sur un DataFrame date/close/high/low/volume déjà chargé."""
    key = ticker.upper()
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

    if strategie in ("rsi2_sma200", "connors_pullback"):
        runner = run_rsi2_sma200 if strategie == "rsi2_sma200" else run_connors_pullback
        try:
            result, coverage = runner(frame["close"], frame["date"], frais_pct)
        except InsufficientHistoryError as exc:
            return BacktestResponse(
                ticker=key,
                strategie=strategie,
                disponible=False,
                n_seances=exc.have,
                periode_debut=_as_date(frame["date"].iloc[0]),
                periode_fin=_as_date(frame["date"].iloc[-1]),
                frais_par_transaction_pct=frais_pct,
                message=sma200_insufficient_message(exc.have),
            )
        extra = coverage
        if result.n_entrees < RSI2_MIN_TRADES_WARN:
            low = _rsi2_low_trades_message(result.n_entrees)
            extra = f"{coverage} {low}" if coverage else low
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
            message=extra,
        )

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
        if strategie in ("rsi2", "rsi2_sma200", "roc", "donchian", "ibs"):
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


def backtest_from_points(
    ticker: str,
    points: list[PointHistorique],
    strategie: StrategieBacktest,
    frais_pct: float = DEFAULT_FEE_PCT,
) -> BacktestResponse:
    """Backtest sur une série de points déjà chargés (réutilisé par le scan)."""
    return backtest_frame(ticker, bars_to_frame(points), strategie, frais_pct)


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


@dataclass(frozen=True)
class SignauxConnors:
    """Entrées Connors, et cours des titres dont la clôture dépasse la SMA10.

    `dessus_sma10` ne sert qu'à sortir une ligne déjà ouverte. Un titre au-dessus
    de la SMA10 peut quand même être une entrée s'il n'est pas détenu.
    """

    entrees: list[SignalJourItem]
    dessus_sma10: dict[str, float]


def signaux_connors_du_jour() -> SignauxConnors:
    """Dernière séance : RSI(2)<10 et Close>SMA200 pour entrer, Close>SMA10 pour sortir."""
    grouped: dict[str, list[tuple]] = {}
    for row in load_scan_rows():
        grouped.setdefault(row[0], []).append(row)
    noms = latest_noms_by_ticker()
    entrees: list[SignalJourItem] = []
    dessus: dict[str, float] = {}

    for ticker, rows in grouped.items():
        frame = _frame_from_rows(rows)
        if frame.empty:
            continue
        spans = contiguous_spans(frame["date"])
        start, end = spans[-1]
        sl_close = frame["close"].iloc[start : end + 1].reset_index(drop=True)
        sl_dates = frame["date"].iloc[start : end + 1].reset_index(drop=True)
        n = len(sl_close)
        if n < SMA10_PERIOD:
            continue
        courte = sma(sl_close, SMA10_PERIOD)
        rsi = rsi_wilder(sl_close, period=RSI2_PERIOD)
        prix = float(sl_close.iloc[-1])
        ma10 = courte.iloc[-1]
        seance = sl_dates.iloc[-1]
        if not pd.isna(ma10) and prix > float(ma10):
            dessus[ticker.upper()] = prix
        if n < SMA200_PERIOD or pd.isna(rsi.iloc[-1]):
            continue
        lente = sma(sl_close, SMA200_PERIOD)
        ma200 = lente.iloc[-1]
        val = float(rsi.iloc[-1])
        if pd.isna(ma200) or val >= RSI2_ENTRY or prix <= float(ma200):
            continue
        entrees.append(
            SignalJourItem(
                ticker=ticker.upper(),
                nom=noms.get(ticker, ticker),
                sens="entree",
                rsi2=round(val, 2),
                cours=prix,
                n_seances=n,
                seance=seance,
            )
        )

    entrees.sort(key=lambda item: item.rsi2)
    return SignauxConnors(entrees=entrees, dessus_sma10=dessus)


def signaux_rsi2_du_jour() -> SignauxJourResponse:
    """RSI(2) sur la dernière barre de chaque ticker (seuils entry/exit du backtest)."""
    grouped: dict[str, list[tuple]] = {}
    for row in load_scan_rows():
        grouped.setdefault(row[0], []).append(row)
    noms = latest_noms_by_ticker()
    entrees: list[SignalJourItem] = []
    sorties: list[SignalJourItem] = []
    seance_ref: date | None = None

    for ticker, rows in grouped.items():
        if len(rows) < RSI2_MIN_BARS:
            continue
        frame = _frame_from_rows(rows)
        rsi = rsi_wilder(frame["close"], period=RSI2_PERIOD)
        last = rsi.iloc[-1]
        if pd.isna(last):
            continue
        val = float(last)
        cours = float(frame["close"].iloc[-1])
        seance = frame["date"].iloc[-1]
        if seance_ref is None or seance > seance_ref:
            seance_ref = seance
        item = SignalJourItem(
            ticker=ticker.upper(),
            nom=noms.get(ticker, ticker),
            sens="entree" if val < RSI2_ENTRY else "sortie",
            rsi2=round(val, 2),
            cours=cours,
            n_seances=len(frame),
            seance=seance,
        )
        if val < RSI2_ENTRY:
            entrees.append(item)
        elif val > RSI2_EXIT:
            sorties.append(item)

    entrees.sort(key=lambda i: i.rsi2)
    sorties.sort(key=lambda i: i.rsi2, reverse=True)
    return SignauxJourResponse(
        strategie="rsi2",
        seance=seance_ref,
        entry=RSI2_ENTRY,
        exit=RSI2_EXIT,
        n_entrees=len(entrees),
        n_sorties=len(sorties),
        entrees=entrees,
        sorties=sorties,
    )


def _frame_from_rows(rows: list[tuple]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(columns=["date", "close", "high", "low", "volume"])
    return pd.DataFrame(
        {
            "date": [row[1] for row in rows],
            "close": [row[2] for row in rows],
            "high": [row[3] if row[3] is not None else float("nan") for row in rows],
            "low": [row[4] if row[4] is not None else float("nan") for row in rows],
            "volume": [row[5] if row[5] is not None else float("nan") for row in rows],
        }
    )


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
    grouped: dict[str, list[tuple]] = {}
    for row in load_scan_rows():
        grouped.setdefault(row[0], []).append(row)
    noms = latest_noms_by_ticker()
    items: list[BacktestScanItem] = []
    for ticker, rows in grouped.items():
        resp = backtest_frame(ticker, _frame_from_rows(rows), strategie, frais_pct)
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
