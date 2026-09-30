"""Indicateurs : SMA, RSI Wilder et volume relatif sur séries connues."""

from datetime import date, timedelta

import pandas as pd

from app.indicators import (
    InsufficientHistoryError,
    compute_from_frame,
    relative_volume,
    rsi_wilder,
    sma,
)


def test_sma20_on_1_to_20_is_10_5():
    close = pd.Series([float(i) for i in range(1, 21)])
    result = sma(close, 20)
    assert pd.isna(result.iloc[18])
    assert result.iloc[19] == 10.5


def test_rsi_alternating_series_is_50():
    # 15 clôtures : 10, 11, 10, 11, ... 10 → 14 variations ±1, 7 hausses / 7 baisses
    close = pd.Series([10.0 if i % 2 == 0 else 11.0 for i in range(15)])
    rsi = rsi_wilder(close)
    assert pd.isna(rsi.iloc[13])
    assert round(float(rsi.iloc[14]), 6) == 50.0


def test_rsi_strictly_rising_is_100():
    close = pd.Series([float(10 + i) for i in range(15)])
    rsi = rsi_wilder(close)
    assert float(rsi.iloc[14]) == 100.0


def test_rsi2_hand_verified_on_three_closes():
    """RSI(2) : première valeur à l'index 2 (3 clôtures, 2 variations).

    100 → 102 (+2) → 101 (−1)
    avg_gain = 1.0, avg_loss = 0.5, RS = 2 → RSI = 100 − 100/3 ≈ 66.6667
    """
    close = pd.Series([100.0, 102.0, 101.0])
    rsi = rsi_wilder(close, period=2)
    assert pd.isna(rsi.iloc[0]) and pd.isna(rsi.iloc[1])
    assert abs(float(rsi.iloc[2]) - (100.0 - 100.0 / 3.0)) < 1e-9


def test_rsi_default_period_still_14():
    close = pd.Series([float(10 + i) for i in range(15)])
    assert float(rsi_wilder(close).iloc[14]) == float(rsi_wilder(close, period=14).iloc[14])


def test_relative_volume_flat_is_one():
    volume = pd.Series([100.0] * 20)
    rel = relative_volume(volume, 20)
    assert rel.iloc[19] == 1.0


def test_compute_from_frame_partial_when_history_short():
    start = date(2026, 1, 2)
    rows = [
        {"date": start + timedelta(days=i), "close": 100.0 + i, "volume": 1000.0}
        for i in range(10)
    ]
    snap = compute_from_frame(pd.DataFrame(rows))
    assert snap.n_seances == 10
    assert snap.mm20 is None
    assert snap.mm50 is None
    assert snap.rsi is None
    assert snap.volume_relatif is None
    assert "MM50" in snap.missing
    assert "encore 40 jours nécessaires" in (snap.message or "")


def test_insufficient_history_error_message():
    err = InsufficientHistoryError("MM50", 1, 50)
    assert str(err) == "historique insuffisant pour MM50, encore 49 jours nécessaires"


def test_mm20_available_before_mm50():
    start = date(2026, 1, 2)
    rows = [
        {"date": start + timedelta(days=i), "close": 50.0, "volume": 10.0}
        for i in range(20)
    ]
    snap = compute_from_frame(pd.DataFrame(rows))
    assert snap.mm20 == 50.0
    assert snap.mm50 is None
    assert snap.volume_relatif == 1.0
    assert "MM50" in snap.missing
