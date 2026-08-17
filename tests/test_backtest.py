"""Backtests : croisements MM, RSI extrême, frais, buy & hold."""

from datetime import date, timedelta

import pandas as pd

from app.backtest import apply_signals, detect_mm_cross, detect_rsi_extremes, run_backtest
from app.indicators import InsufficientHistoryError, sma


def test_mm_cross_up_and_down():
    mm20 = pd.Series([1.0, 1.0, 3.0, 3.0, 0.5])
    mm50 = pd.Series([2.0, 2.0, 2.0, 2.0, 2.0])
    signals = detect_mm_cross(mm20, mm50)
    kinds = [s.kind for s in signals]
    assert kinds == ["entree", "sortie"]
    assert signals[0].index == 2
    assert signals[1].index == 4


def test_rsi_crosses_30_and_70():
    rsi = pd.Series([40.0, 25.0, 50.0, 75.0])
    signals = detect_rsi_extremes(rsi)
    assert [s.kind for s in signals] == ["entree", "sortie"]


def test_buy_and_hold_fees():
    # 100 → 110, deux transactions à 0,4 %
    close = pd.Series([100.0, 110.0])
    dates = pd.Series([date(2026, 1, 2), date(2026, 1, 5)])
    result = apply_signals(close, dates, [], frais_pct=0.4)
    expected_bh = ((1.0 * 0.996) / 100.0) * 110.0 * 0.996
    assert result.n_signaux == 0
    assert result.performance_buy_and_hold_pct == round((expected_bh - 1.0) * 100.0, 4)
    # Sans signal : cash reste 1.0 (pas de position)
    assert result.performance_strategie_pct == 0.0


def test_strategy_applies_fee_on_entry_and_exit():
    close = pd.Series([100.0, 100.0, 110.0])
    dates = pd.Series([date(2026, 1, 2), date(2026, 1, 5), date(2026, 1, 6)])
    from app.backtest import TradeSignal

    result = apply_signals(
        close,
        dates,
        [TradeSignal(0, "entree"), TradeSignal(2, "sortie")],
        frais_pct=0.4,
    )
    expected = (1.0 * 0.996 / 100.0) * 110.0 * 0.996
    assert result.n_entrees == 1
    assert result.n_sorties == 1
    assert result.performance_strategie_pct == round((expected - 1.0) * 100.0, 4)


def test_mm_cross_backtest_beats_or_trails_hold_on_synthetic_trend():
    # 51 jours plats à 100, puis 30 jours à 130 : MM20 croise MM50 vers le haut.
    flats = [100.0] * 51
    rally = [130.0] * 30
    close = pd.Series(flats + rally)
    start = date(2025, 1, 2)
    dates = pd.Series([start + timedelta(days=i) for i in range(len(close))])
    mm20 = sma(close, 20)
    mm50 = sma(close, 50)
    assert pd.notna(mm50.iloc[-1])
    result = run_backtest(close, dates, "mm_cross", frais_pct=0.45)
    assert result.n_signaux >= 1
    assert result.n_entrees >= 1
    assert result.performance_buy_and_hold_pct != 0.0


def test_rsi_backtest_insufficient_history():
    close = pd.Series([10.0, 11.0, 10.0])
    dates = pd.Series([date(2026, 1, 2) + timedelta(days=i) for i in range(3)])
    try:
        run_backtest(close, dates, "rsi")
        assert False, "devrait lever InsufficientHistoryError"
    except InsufficientHistoryError as exc:
        assert "encore 12 jours nécessaires" in str(exc)
