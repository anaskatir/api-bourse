"""Indicateurs techniques calculés sur les barres quotidiennes locales.

Uniquement MM20, MM50, RSI(14) Wilder et volume relatif.
Pas de machine learning, pas de prévision chiffrée.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date

import pandas as pd

from app.db import history_for
from app.models import IndicateursResponse, PointHistorique

logger = logging.getLogger(__name__)

MM20_PERIOD = 20
MM50_PERIOD = 50
RSI_PERIOD = 14
VOLUME_PERIOD = 20
# RSI Wilder : 14 variations => 15 clôtures
RSI_MIN_BARS = RSI_PERIOD + 1


class InsufficientHistoryError(Exception):
    """Pas assez de séances locales pour un indicateur donné."""

    def __init__(self, indicateur: str, have: int, need: int) -> None:
        self.indicateur = indicateur
        self.have = have
        self.need = need
        still = max(0, need - have)
        super().__init__(f"historique insuffisant pour {indicateur}, encore {still} jours nécessaires")


@dataclass(frozen=True)
class IndicatorSnapshot:
    date: date | None
    n_seances: int
    mm20: float | None
    mm50: float | None
    rsi: float | None
    volume_relatif: float | None
    missing: tuple[str, ...]

    @property
    def message(self) -> str | None:
        if not self.missing:
            return None
        parts: list[str] = []
        for name in self.missing:
            need = {"MM20": MM20_PERIOD, "MM50": MM50_PERIOD, "RSI": RSI_MIN_BARS, "volume_relatif": VOLUME_PERIOD}[
                name
            ]
            still = max(0, need - self.n_seances)
            parts.append(f"historique insuffisant pour {name}, encore {still} jours nécessaires")
        return " ; ".join(parts)


def sma(series: pd.Series, window: int) -> pd.Series:
    """Moyenne mobile arithmétique."""
    return series.rolling(window=window, min_periods=window).mean()


def rsi_wilder(close: pd.Series, period: int = RSI_PERIOD) -> pd.Series:
    """RSI de Wilder (moyenne lissée, réglage standard 14).

    Première valeur à l'index `period` (soit period+1 clôtures, period variations).
    """
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = pd.Series(index=close.index, dtype=float)
    avg_loss = pd.Series(index=close.index, dtype=float)
    rsi = pd.Series(index=close.index, dtype=float)

    for i in range(len(close)):
        if i < period:
            continue
        if i == period:
            # gain/loss[1 .. period] : rolling natif inclut éventuellement NaN en 0
            avg_gain.iloc[i] = float(gain.iloc[1 : period + 1].mean())
            avg_loss.iloc[i] = float(loss.iloc[1 : period + 1].mean())
        else:
            prev_g = float(avg_gain.iloc[i - 1])
            prev_l = float(avg_loss.iloc[i - 1])
            avg_gain.iloc[i] = (prev_g * (period - 1) + float(gain.iloc[i])) / period
            avg_loss.iloc[i] = (prev_l * (period - 1) + float(loss.iloc[i])) / period

        ag = float(avg_gain.iloc[i])
        al = float(avg_loss.iloc[i])
        if al == 0.0:
            rsi.iloc[i] = 100.0 if ag > 0.0 else 50.0
        else:
            rs = ag / al
            rsi.iloc[i] = 100.0 - (100.0 / (1.0 + rs))
    return rsi


def relative_volume(volume: pd.Series, window: int = VOLUME_PERIOD) -> pd.Series:
    """Volume du jour / moyenne des `window` derniers volumes (jour inclus)."""
    mean = volume.rolling(window=window, min_periods=window).mean()
    return volume / mean


def bars_to_frame(points: list[PointHistorique]) -> pd.DataFrame:
    if not points:
        return pd.DataFrame(columns=["date", "close", "high", "low", "volume"])
    return pd.DataFrame(
        {
            "date": [p.date for p in points],
            "close": [p.cours_cloture for p in points],
            "high": [p.plus_haut if p.plus_haut is not None else float("nan") for p in points],
            "low": [p.plus_bas if p.plus_bas is not None else float("nan") for p in points],
            "volume": [p.volume if p.volume is not None else float("nan") for p in points],
        }
    ).sort_values("date")


def filter_ohlc_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Ne garde que les séances avec plus_haut et plus_bas renseignés (requis pour IBS)."""
    if frame.empty or "high" not in frame.columns or "low" not in frame.columns:
        return pd.DataFrame(columns=frame.columns if len(frame.columns) else ["date", "close", "high", "low", "volume"])
    return frame.dropna(subset=["high", "low"]).reset_index(drop=True)


def compute_from_frame(frame: pd.DataFrame) -> IndicatorSnapshot:
    """Calcule les indicateurs sur un DataFrame `date, close, volume`."""
    n = len(frame)
    missing: list[str] = []
    last_date = frame["date"].iloc[-1] if n else None

    mm20 = mm50 = rsi = vol_rel = None
    if n >= MM20_PERIOD:
        mm20 = float(sma(frame["close"], MM20_PERIOD).iloc[-1])
    else:
        missing.append("MM20")
        logger.info("MM20: %s", InsufficientHistoryError("MM20", n, MM20_PERIOD))

    if n >= MM50_PERIOD:
        mm50 = float(sma(frame["close"], MM50_PERIOD).iloc[-1])
    else:
        missing.append("MM50")
        logger.info("MM50: %s", InsufficientHistoryError("MM50", n, MM50_PERIOD))

    if n >= RSI_MIN_BARS:
        rsi = float(rsi_wilder(frame["close"]).iloc[-1])
    else:
        missing.append("RSI")
        logger.info("RSI: %s", InsufficientHistoryError("RSI", n, RSI_MIN_BARS))

    vol = frame["volume"]
    if n >= VOLUME_PERIOD and vol.notna().sum() >= VOLUME_PERIOD:
        vol_rel = float(relative_volume(vol).iloc[-1])
    else:
        missing.append("volume_relatif")
        logger.info("volume_relatif: %s", InsufficientHistoryError("volume_relatif", n, VOLUME_PERIOD))

    return IndicatorSnapshot(
        date=last_date,
        n_seances=n,
        mm20=mm20,
        mm50=mm50,
        rsi=rsi,
        volume_relatif=vol_rel,
        missing=tuple(missing),
    )


def compute_indicators(ticker: str) -> IndicateursResponse:
    """Dernière valeur disponible de chaque indicateur pour `ticker`."""
    points = history_for(ticker)
    snap = compute_from_frame(bars_to_frame(points))
    return IndicateursResponse(
        ticker=ticker.upper(),
        seance=snap.date,
        n_seances=snap.n_seances,
        mm20=None if snap.mm20 is None else round(snap.mm20, 4),
        mm50=None if snap.mm50 is None else round(snap.mm50, 4),
        rsi=None if snap.rsi is None else round(snap.rsi, 2),
        volume_relatif=None if snap.volume_relatif is None else round(snap.volume_relatif, 4),
        message=snap.message,
    )
