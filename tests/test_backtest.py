"""Backtests : croisements MM, RSI extrême, IBS, frais, buy & hold."""

from datetime import date, timedelta

import pandas as pd

from app.backtest import (
    apply_signals,
    backtest_frame,
    compute_ibs,
    detect_connors_pullback,
    detect_ibs_levels,
    detect_mm_cross,
    detect_rsi2_sma200,
    detect_rsi_extremes,
    run_backtest,
    sma200_insufficient_message,
)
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


def test_ibs_formula_and_levels():
    # H=12, L=8 → range 4. Close 8.4 → IBS 0.1 ; close 11.6 → IBS 0.9
    close = pd.Series([8.4, 10.0, 11.6])
    high = pd.Series([12.0, 12.0, 12.0])
    low = pd.Series([8.0, 8.0, 8.0])
    ibs = compute_ibs(close, high, low)
    assert abs(float(ibs.iloc[0]) - 0.1) < 1e-9
    assert abs(float(ibs.iloc[2]) - 0.9) < 1e-9
    signals = detect_ibs_levels(ibs)
    assert [s.kind for s in signals] == ["entree", "sortie"]
    assert signals[0].index == 0
    assert signals[1].index == 2


def test_ibs_nan_when_high_equals_low():
    ibs = compute_ibs(pd.Series([10.0]), pd.Series([10.0]), pd.Series([10.0]))
    assert pd.isna(ibs.iloc[0])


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
    assert result.win_rate_pct == 100.0
    assert result.duree_moyenne_seances == 2.0


def test_win_rate_and_duration_mixed_trades():
    from app.backtest import TradeSignal

    # Trade 1: 100 → 90 (perte) durée 1 ; Trade 2: 90 → 100 (gain) durée 1
    close = pd.Series([100.0, 90.0, 90.0, 100.0])
    dates = pd.Series([date(2026, 1, i) for i in range(2, 6)])
    result = apply_signals(
        close,
        dates,
        [
            TradeSignal(0, "entree"),
            TradeSignal(1, "sortie"),
            TradeSignal(2, "entree"),
            TradeSignal(3, "sortie"),
        ],
        frais_pct=0.0,
    )
    assert result.n_entrees == 2
    assert result.win_rate_pct == 50.0
    assert result.duree_moyenne_seances == 1.0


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


def test_ibs_backtest_entry_exit_with_fees():
    # 5 séances OHLC : entrée IBS<0.2 puis sortie IBS>0.8
    close = pd.Series([8.4, 9.0, 10.0, 10.5, 11.6])
    high = pd.Series([12.0, 12.0, 12.0, 12.0, 12.0])
    low = pd.Series([8.0, 8.0, 8.0, 8.0, 8.0])
    dates = pd.Series([date(2026, 9, 1) + timedelta(days=i) for i in range(5)])
    result = run_backtest(close, dates, "ibs", frais_pct=0.45, high=high, low=low)
    assert result.n_entrees == 1
    assert result.n_sorties == 1
    expected = (1.0 * 0.9955 / 8.4) * 11.6 * 0.9955
    assert result.performance_strategie_pct == round((expected - 1.0) * 100.0, 4)


def test_ibs_backtest_insufficient_history():
    close = pd.Series([10.0, 11.0])
    high = pd.Series([12.0, 12.0])
    low = pd.Series([8.0, 8.0])
    dates = pd.Series([date(2026, 9, 1), date(2026, 9, 2)])
    try:
        run_backtest(close, dates, "ibs", high=high, low=low)
        assert False, "devrait lever InsufficientHistoryError"
    except InsufficientHistoryError as exc:
        assert exc.have == 2
        assert exc.need == 5


def _rsi2_mean_revert_closes(n: int = 40) -> list[float]:
    """Alternance de baisses / hausses marquées pour forcer RSI(2) < 10 puis > 60."""
    prices = [100.0]
    for i in range(1, n):
        falling = ((i - 1) // 4) % 2 == 0
        prices.append(prices[-1] * (0.90 if falling else 1.12))
    return prices


def test_rsi2_levels_entry_and_exit():
    from app.backtest import detect_rsi2_levels
    from app.indicators import rsi_wilder

    close = pd.Series(_rsi2_mean_revert_closes(24))
    rsi = rsi_wilder(close, period=2)
    signals = detect_rsi2_levels(rsi)
    kinds = [s.kind for s in signals]
    assert "entree" in kinds and "sortie" in kinds
    # Première entrée avant la première sortie
    assert kinds.index("entree") < kinds.index("sortie")


def test_rsi2_backtest_applies_fees_and_trades():
    closes = _rsi2_mean_revert_closes(40)
    close = pd.Series(closes)
    dates = pd.Series([date(2026, 1, 2) + timedelta(days=i) for i in range(len(closes))])
    result = run_backtest(close, dates, "rsi2", frais_pct=0.45)
    assert result.n_entrees >= 1
    assert result.n_sorties >= 1
    # Buy & hold : frais à l'achat et à la vente sur toute la période
    fee = 0.9955
    expected_bh = (fee / closes[0]) * closes[-1] * fee
    assert result.performance_buy_and_hold_pct == round((expected_bh - 1.0) * 100.0, 4)


def test_rsi2_insufficient_history():
    close = pd.Series([100.0, 101.0, 99.0, 98.0, 97.0])
    dates = pd.Series([date(2026, 1, 2) + timedelta(days=i) for i in range(5)])
    try:
        run_backtest(close, dates, "rsi2")
        assert False, "devrait lever InsufficientHistoryError"
    except InsufficientHistoryError as exc:
        assert exc.need == 15
        assert "RSI(2)" in str(exc)


def test_sma200_known_value_and_warmup():
    series = pd.Series([float(i) for i in range(1, 201)])
    out = sma(series, 200)
    assert pd.isna(out.iloc[198])
    assert out.iloc[199] == 100.5


def test_rsi2_sma200_blocks_entry_when_close_below_sma(monkeypatch):
    close = pd.Series([100.0] * 200)

    def fake_rsi(series, period=2):
        out = pd.Series([50.0] * len(series))
        out.iloc[-1] = 5.0
        return out

    monkeypatch.setattr("app.backtest.rsi_wilder", fake_rsi)
    monkeypatch.setattr("app.backtest.sma", lambda series, window: pd.Series([110.0] * len(series)))
    signals = detect_rsi2_sma200(close)
    assert not any(sig.kind == "entree" for sig in signals)


def test_rsi2_sma200_allows_entry_when_close_above_sma(monkeypatch):
    close = pd.Series([100.0] * 200)

    def fake_rsi(series, period=2):
        out = pd.Series([50.0] * len(series))
        out.iloc[-1] = 5.0
        return out

    monkeypatch.setattr("app.backtest.rsi_wilder", fake_rsi)
    monkeypatch.setattr("app.backtest.sma", lambda series, window: pd.Series([90.0] * len(series)))
    signals = detect_rsi2_sma200(close)
    assert any(sig.kind == "entree" and sig.index == 199 for sig in signals)


def test_rsi2_sma200_insufficient_uses_longest_contiguous_segment():
    left = [date(2026, 1, 2) + timedelta(days=i) for i in range(40)]
    right_start = left[-1] + timedelta(days=20)
    right = [right_start + timedelta(days=i) for i in range(30)]
    frame = pd.DataFrame(
        {
            "date": left + right,
            "close": [100.0] * (len(left) + len(right)),
        }
    )
    response = backtest_frame("TEST", frame, "rsi2_sma200")
    assert response.disponible is False
    assert response.message == sma200_insufficient_message(40)
    assert response.n_seances == 40


def test_rsi2_sma200_drops_short_tail_after_gap():
    long_n = 220
    short_n = 30
    start = date(2024, 1, 2)
    long_dates = [start + timedelta(days=i) for i in range(long_n)]
    gap_start = long_dates[-1] + timedelta(days=20)
    short_dates = [gap_start + timedelta(days=i) for i in range(short_n)]
    dates = long_dates + short_dates
    frame = pd.DataFrame({"date": dates, "close": [100.0 + (i % 7) for i in range(len(dates))]})
    response = backtest_frame("TEST", frame, "rsi2_sma200")
    assert response.disponible is True
    assert response.n_seances == long_n
    assert response.periode_fin == long_dates[-1]
    assert response.message is not None
    assert "Résultat basé sur les données jusqu'au 2024-08-08" in response.message or (
        f"jusqu'au {long_dates[-1].isoformat()}" in response.message
    )
    assert "période récente" in response.message
    assert f"{short_n}/200" in response.message


def test_connors_ne_sort_pas_le_jour_de_l_entree(monkeypatch):
    close = pd.Series([100.0] * 200)

    def fake_rsi(series, period=2):
        out = pd.Series([50.0] * len(series))
        out.iloc[-1] = 5.0
        return out

    def fake_sma(series, window):
        if window == 200:
            return pd.Series([90.0] * len(series))
        if window == 10:
            return pd.Series([90.0] * len(series))
        raise AssertionError(window)

    monkeypatch.setattr("app.backtest.rsi_wilder", fake_rsi)
    monkeypatch.setattr("app.backtest.sma", fake_sma)
    signals = detect_connors_pullback(close)
    assert [sig for sig in signals if sig.kind == "entree" and sig.index == 199]
    assert not any(sig.kind == "sortie" and sig.index == 199 for sig in signals)


def test_connors_sort_le_lendemain_si_close_depasse_sma10(monkeypatch):
    close = pd.Series([100.0] * 200)

    def fake_rsi(series, period=2):
        out = pd.Series([50.0] * len(series))
        out.iloc[-2] = 5.0
        return out

    def fake_sma(series, window):
        if window == 200:
            return pd.Series([90.0] * len(series))
        if window == 10:
            out = pd.Series([110.0] * len(series))
            out.iloc[-1] = 90.0
            return out
        raise AssertionError(window)

    monkeypatch.setattr("app.backtest.rsi_wilder", fake_rsi)
    monkeypatch.setattr("app.backtest.sma", fake_sma)
    signals = detect_connors_pullback(close)
    assert any(sig.kind == "entree" and sig.index == 198 for sig in signals)
    assert any(sig.kind == "sortie" and sig.index == 199 for sig in signals)


def test_connors_bloque_l_entree_sous_sma200(monkeypatch):
    close = pd.Series([100.0] * 200)

    def fake_rsi(series, period=2):
        out = pd.Series([50.0] * len(series))
        out.iloc[-1] = 5.0
        return out

    def fake_sma(series, window):
        return pd.Series([110.0] * len(series))

    monkeypatch.setattr("app.backtest.rsi_wilder", fake_rsi)
    monkeypatch.setattr("app.backtest.sma", fake_sma)
    signals = detect_connors_pullback(close)
    assert not any(sig.kind == "entree" for sig in signals)


def test_connors_exclut_le_segment_recent_trop_court():
    long_n = 220
    short_n = 30
    start = date(2024, 1, 2)
    long_dates = [start + timedelta(days=i) for i in range(long_n)]
    gap_start = long_dates[-1] + timedelta(days=20)
    short_dates = [gap_start + timedelta(days=i) for i in range(short_n)]
    frame = pd.DataFrame(
        {"date": long_dates + short_dates, "close": [100.0 + (i % 7) for i in range(long_n + short_n)]}
    )
    response = backtest_frame("TEST", frame, "connors_pullback")
    assert response.disponible is True
    assert response.n_seances == long_n
    assert response.periode_fin == long_dates[-1]
    assert response.message is not None
    assert "période récente" in response.message
    assert f"{short_n}/200" in response.message
