"""Moteur d'essai paper trading Swing Liquide MASI (`swing_masi`).

Architecture v5 (TRIO + 4 briques quantitatives & financières) :
1. Exécution T+1 réelle à l'ouverture J+1 + frais TTC Bourse de Casablanca (0,60 %/ordre) ;
2. Bi-Poche configurable (ex. 60 % Socle OPCVM Monétaire sanctuarisé / 40 % Moteur Swing) ;
3. Volatility Sizing par ATR(20) : taille de position calibrée pour limiter la perte à risk_pct (1,5–2 %) ;
4. Dividendes Total Return (crédit net après RAS + ajustement des stops) & Liste Blanche Qualité AMMC ;
5. Filtre de liquidité ADV20 (>= 300 000 MAD, ticket <= 3 % ADV20) et régime macro MASI > MM50 ;
6. TRIO v5 : Classement Score Flash Momentum + Trailing Stop défensif -6 % (MASI < MM50) + Time Stop 40j (< +2 %).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
from fastapi import HTTPException

from app.db import (
    all_history_window,
    as_casablanca,
    dernier_cours,
    essai_actif,
    essai_archiver_tout,
    essai_creer,
    essai_dernier,
    essai_evenements,
    essai_nav_historique,
    essai_pending_orders,
    essai_positions,
    essai_sauver_etat,
    index_history_for,
    latest_noms_by_ticker,
    trading_date_for,
)
from app.indicators import rsi_wilder
from app.models import (
    EssaiCandidatLiveOut,
    EssaiDemarrerBody,
    EssaiEtatResponse,
    EssaiEvenementOut,
    EssaiNavPointOut,
    EssaiOrdrePendingOut,
    EssaiPositionOut,
    EssaiRegimeLiveOut,
    EssaiRunOut,
)

logger = logging.getLogger(__name__)

_DATA_DIR = Path(__file__).resolve().parent / "data"

STRATEGIE_SWING = "swing_masi"
FRAIS_PCT = 0.60
FRAIS = FRAIS_PCT / 100.0  # 0.006
TAUX_CASH_NET_ANNUEL = 1.84
DAILY_CASH_RATE = (1.0 + TAUX_CASH_NET_ANNUEL / 100.0) ** (1.0 / 252.0) - 1.0

CAPITAL_DEFAUT = 15000.0
DUREE_DEFAUT = 90
SOCLE_DEFAUT_PCT = 60.0
RISK_PCT_DEFAUT = 1.5

MAX_POSITIONS = 3
MAX_PCT_PAR_POSITION = 0.35
CASH_FLOOR_PCT = 0.18

MIN_ADV20_MAD = 300_000.0
MIN_SEANCES_ACTIVES_20 = 15
MAX_TICKET_PCT_ADV20 = 0.03

STOP_LOSS_PCT = 0.08
TRAILING_STOP_PCT = 0.12
TRAILING_STOP_DEFENSIF_PCT = 0.06
TIME_STOP_SEANCES = 40
TIME_STOP_GAIN_MIN_PCT = 0.02
ROC60_MIN = 0.05
RSI14_MAX = 75.0


@dataclass
class _TickerAnalysis:
    ticker: str
    nom: str
    cours: float
    mm20: float | None
    mm50: float | None
    mm100: float | None
    roc60: float | None
    rsi14: float | None
    atr20: float | None
    atr20_pct: float | None
    vol5_ratio: float | None
    flash_score: float | None
    qualite_ammc: str
    adv20_mad: float
    seances_actives_20: int
    eligible_liquide: bool
    eligible_tendance: bool
    motif: str
    bar_du_jour: object | None  # PointHistorique | None


@dataclass
class _UniversAnalysis:
    seance: date | None
    masi: float | None
    masi_mm50: float | None
    ecart_mm50_pct: float | None
    regime_haussier: bool
    tickers: dict[str, _TickerAnalysis]
    candidats_tries: list[_TickerAnalysis]
    nb_liquides: int
    nb_signaux_entree: int


def _charger_dividendes() -> dict[tuple[str, str], dict]:
    path = _DATA_DIR / "dividendes_masi.json"
    if not path.is_file():
        return {}
    try:
        items = json.loads(path.read_text(encoding="utf-8"))
        out: dict[tuple[str, str], dict] = {}
        for item in items:
            tk = str(item.get("ticker", "")).upper().strip()
            dt = str(item.get("date_detachement", "")).strip()
            if tk and dt:
                out[(tk, dt)] = item
        return out
    except Exception:  # noqa: BLE001
        logger.exception("Lecture dividendes_masi.json impossible")
        return {}


def _charger_fondamentaux() -> dict[str, str]:
    path = _DATA_DIR / "fondamentaux_masi.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        exclus = data.get("exclus") or {}
        return {str(k).upper().strip(): str(v) for k, v in exclus.items()}
    except Exception:  # noqa: BLE001
        logger.exception("Lecture fondamentaux_masi.json impossible")
        return {}


def _resume_scanner_jour(univers: _UniversAnalysis) -> str:
    """Synthétise en une phrase les motifs principaux du scanner liquide du jour."""
    if univers.nb_liquides <= 0:
        return ""
    groupes: dict[str, list[str]] = {
        "non alignés": [],
        "sous MM100": [],
        "ROC60 ≤ +5 %": [],
        "RSI ≥ 75": [],
        "exclus AMMC": [],
    }
    for cand in univers.candidats_tries:
        if cand.eligible_tendance:
            continue
        m = cand.motif
        if "AMMC" in m:
            groupes["exclus AMMC"].append(cand.ticker)
        elif "non alignée" in m:
            groupes["non alignés"].append(cand.ticker)
        elif "MM100" in m:
            groupes["sous MM100"].append(cand.ticker)
        elif "ROC60" in m:
            groupes["ROC60 ≤ +5 %"].append(cand.ticker)
        elif "RSI" in m:
            groupes["RSI ≥ 75"].append(cand.ticker)

    morceaux: list[str] = []
    for label, tickers in groupes.items():
        if tickers:
            morceaux.append(f"{', '.join(tickers[:3])} {label}")
    detail = f" : {' · '.join(morceaux[:3])}" if morceaux else ""
    return (
        f"{univers.nb_signaux_entree} titre(s) éligible(s) sur {univers.nb_liquides} valeurs liquides"
        f"{detail}."
    )


def _fees(notional: float) -> float:
    return round(notional * FRAIS, 2)


def _max_shares(budget: float, price: float) -> int:
    if price <= 0 or budget <= 0:
        return 0
    return int(budget // (price * (1.0 + FRAIS)))


def _turnover_mad(pt) -> float:
    if pt is None or pt.volume is None or pt.volume <= 0 or pt.cours_cloture <= 0:
        return 0.0
    if pt.source == "kaggle-cse":
        return float(pt.volume) * float(pt.cours_cloture)
    return float(pt.volume)


def _mediane(values: list[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    mid = len(s) // 2
    if len(s) % 2 == 1:
        return float(s[mid])
    return float((s[mid - 1] + s[mid]) / 2.0)


def _calc_atr20(pts: list) -> float | None:
    """Calcule l'ATR moyen sur les 20 dernières séances cotées."""
    if len(pts) < 2:
        return None
    sub = pts[-21:]
    trs: list[float] = []
    for i in range(1, len(sub)):
        prev_c = float(sub[i - 1].cours_cloture)
        c = float(sub[i].cours_cloture)
        h = float(sub[i].plus_haut) if sub[i].plus_haut is not None else c
        l = float(sub[i].plus_bas) if sub[i].plus_bas is not None else c
        if h < l:
            h, l = l, h
        tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
        trs.append(tr)
    if not trs:
        return None
    return float(sum(trs[-20:]) / len(trs[-20:]))


def _ticket_cap_atr(
    *,
    eq_moteur: float,
    nav_totale: float,
    adv20_mad: float,
    atr20: float | None,
    price: float,
    risk_pct: float,
) -> float:
    """Calcule le plafond d'achat en combinant 35 % moteur, 3 % ADV20 et risque ATR."""
    base_cap = min(eq_moteur * MAX_PCT_PAR_POSITION, MAX_TICKET_PCT_ADV20 * adv20_mad)
    if price <= 0:
        return 0.0
    stop_dist = max(price * STOP_LOSS_PCT, 2.0 * atr20) if (atr20 is not None and atr20 > 0) else (price * STOP_LOSS_PCT)
    risk_budget = nav_totale * (risk_pct / 100.0)
    atr_notional = (risk_budget / stop_dist) * price if stop_dist > 0 else base_cap
    return min(base_cap, atr_notional)


def analyser_univers(as_of_date: date | None = None) -> _UniversAnalysis:
    """Calcule le régime MASI, la liquidité ADV20, l'ATR20 et les critères AMMC."""
    ref_day = as_of_date or as_casablanca(datetime.now(timezone.utc)).date()
    win_start = ref_day - timedelta(days=600)
    by_ticker = all_history_window(win_start, as_of_date)
    noms = latest_noms_by_ticker()
    masi_pts = index_history_for("MASI", date_from=win_start, date_to=as_of_date)
    exclus_ammc = _charger_fondamentaux()

    from app.scheduler import market_cache

    snap = market_cache.peek()
    live_date: date | None = None
    if snap is not None and snap.actions:
        live_date = trading_date_for(snap.scraped_at)

    date_set: set[date] = {p.date for p in masi_pts}
    filtered_by_ticker: dict[str, list] = {}
    for tk, pts in by_ticker.items():
        sub = [p for p in pts if as_of_date is None or p.date <= as_of_date]
        if sub:
            filtered_by_ticker[tk] = sub
            for p in sub:
                date_set.add(p.date)

    cal_dates = sorted(date_set)
    seance = cal_dates[-1] if cal_dates else live_date

    masi_val: float | None = None
    masi_mm50: float | None = None
    ecart_mm50_pct: float | None = None
    regime_haussier = False

    if len(masi_pts) >= 50:
        masi_val = float(masi_pts[-1].valeur)
        masi_mm50 = sum(float(p.valeur) for p in masi_pts[-50:]) / 50.0
        if masi_mm50 > 0:
            ecart_mm50_pct = (masi_val - masi_mm50) / masi_mm50 * 100.0
        regime_haussier = masi_val > masi_mm50
    elif masi_pts:
        masi_val = float(masi_pts[-1].valeur)
        masi_mm50 = sum(float(p.valeur) for p in masi_pts) / len(masi_pts)
        if masi_mm50 > 0:
            ecart_mm50_pct = (masi_val - masi_mm50) / masi_mm50 * 100.0
        regime_haussier = False

    if len(cal_dates) >= 21:
        adv_window = cal_dates[-21:-1]
    elif len(cal_dates) >= 2:
        adv_window = cal_dates[:-1]
    else:
        adv_window = cal_dates
    vol5_window = cal_dates[-5:]

    tickers_out: dict[str, _TickerAnalysis] = {}
    nb_liquides = 0
    nb_signaux = 0

    for tk, pts in filtered_by_ticker.items():
        by_date = {p.date: p for p in pts}
        first_date = pts[0].date

        aligned_closes: list[float] = []
        last_close: float | None = None
        for d in cal_dates:
            if d < first_date:
                continue
            pt = by_date.get(d)
            if pt is not None and pt.cours_cloture > 0:
                last_close = float(pt.cours_cloture)
            if last_close is not None:
                aligned_closes.append(last_close)

        if not aligned_closes:
            continue

        cours = aligned_closes[-1]
        bar_j = by_date.get(seance) if seance is not None else None

        turnovers: list[float] = []
        actives = 0
        for d in adv_window:
            if d < first_date:
                continue
            tv = _turnover_mad(by_date.get(d))
            turnovers.append(tv)
            if tv > 0:
                actives += 1

        adv20 = _mediane(turnovers) if len(turnovers) >= 15 else 0.0
        eligible_liquide = adv20 >= MIN_ADV20_MAD and actives >= MIN_SEANCES_ACTIVES_20
        if eligible_liquide:
            nb_liquides += 1

        n_cal = len(aligned_closes)
        mm20 = sum(aligned_closes[-20:]) / 20.0 if n_cal >= 20 else None
        mm50 = sum(aligned_closes[-50:]) / 50.0 if n_cal >= 50 else None
        mm100 = sum(aligned_closes[-100:]) / 100.0 if n_cal >= 100 else None
        roc60 = (
            (aligned_closes[-1] / aligned_closes[-61] - 1.0)
            if n_cal >= 61 and aligned_closes[-61] > 0
            else None
        )

        rsi14: float | None = None
        quoted_closes = [float(p.cours_cloture) for p in pts if p.cours_cloture > 0]
        if len(quoted_closes) >= 15:
            rsi_ser = rsi_wilder(pd.Series(quoted_closes, dtype=float), period=14)
            val_rsi = rsi_ser.iloc[-1]
            if pd.notna(val_rsi):
                rsi14 = float(val_rsi)

        atr20 = _calc_atr20(pts)
        atr20_pct = round((atr20 / cours) * 100.0, 2) if (atr20 is not None and cours > 0) else None
        vol5_turns = [_turnover_mad(by_date.get(d)) for d in vol5_window if d >= first_date]
        vol5_mean = (sum(vol5_turns) / len(vol5_turns)) if vol5_turns else 0.0
        vol5_ratio = round(vol5_mean / adv20, 2) if adv20 > 0 else 0.0
        flash_score: float | None = None
        if roc60 is not None and mm50 is not None and mm50 > 0:
            flash_score = round(
                (roc60 * 100.0) + min(vol5_ratio, 3.0) * 10.0 + ((cours / mm50 - 1.0) * 50.0),
                1,
            )
        qualite_ammc = "exclu" if tk in exclus_ammc else "ok"

        eligible_tendance = False
        if qualite_ammc == "exclu":
            motif = f"Exclu fondamental AMMC : {exclus_ammc[tk]}"
        elif not eligible_liquide:
            motif = f"Illiquide (ADV20 {adv20:,.0f} MAD, {actives}/20 séances)".replace(",", " ")
        elif mm20 is None or mm50 is None or mm100 is None or roc60 is None:
            motif = f"Historique insuffisant ({n_cal}/100 séances)"
        elif not (cours > mm20 > mm50 > mm100):
            if cours <= mm100 or mm50 <= mm100:
                motif = "Sous tendance long terme (MM100)"
            else:
                motif = "Tendance non alignée (Clôture > MM20 > MM50)"
        elif roc60 <= ROC60_MIN:
            motif = f"Momentum ROC60 insuffisant ({roc60 * 100:+.1f} % ≤ +5 %)"
        elif rsi14 is not None and rsi14 >= RSI14_MAX:
            motif = f"RSI(14) en surchauffe ({rsi14:.1f} ≥ 75)"
        elif bar_j is None or _turnover_mad(bar_j) <= 0:
            motif = "Pas de volume sur la dernière séance"
        else:
            eligible_tendance = True
            nb_signaux += 1
            if flash_score is not None:
                motif = f"Signal OK · Flash {flash_score:.1f} (ROC60 {roc60 * 100:+.1f} %)"
            else:
                motif = f"Signal Tendance OK (ROC60 {roc60 * 100:+.1f} %)"

        tickers_out[tk] = _TickerAnalysis(
            ticker=tk,
            nom=noms.get(tk, tk),
            cours=round(cours, 2),
            mm20=round(mm20, 2) if mm20 is not None else None,
            mm50=round(mm50, 2) if mm50 is not None else None,
            mm100=round(mm100, 2) if mm100 is not None else None,
            roc60=roc60,
            rsi14=round(rsi14, 2) if rsi14 is not None else None,
            atr20=round(atr20, 4) if atr20 is not None else None,
            atr20_pct=atr20_pct,
            vol5_ratio=vol5_ratio,
            flash_score=flash_score,
            qualite_ammc=qualite_ammc,
            adv20_mad=round(adv20, 0),
            seances_actives_20=actives,
            eligible_liquide=eligible_liquide,
            eligible_tendance=eligible_tendance,
            motif=motif,
            bar_du_jour=bar_j,
        )

    candidats_tries = sorted(
        [t for t in tickers_out.values() if t.eligible_liquide],
        key=lambda t: (
            1 if t.eligible_tendance else 0,
            1 if t.qualite_ammc == "ok" else 0,
            t.flash_score if t.flash_score is not None else -999.0,
            t.roc60 if t.roc60 is not None else -999.0,
            t.adv20_mad,
        ),
        reverse=True,
    )

    return _UniversAnalysis(
        seance=seance,
        masi=round(masi_val, 2) if masi_val is not None else None,
        masi_mm50=round(masi_mm50, 2) if masi_mm50 is not None else None,
        ecart_mm50_pct=round(ecart_mm50_pct, 2) if ecart_mm50_pct is not None else None,
        regime_haussier=regime_haussier,
        tickers=tickers_out,
        candidats_tries=candidats_tries,
        nb_liquides=nb_liquides,
        nb_signaux_entree=nb_signaux,
    )


def _cours_ref(
    ticker: str,
    univers: _UniversAnalysis | None,
    fallback: float,
    *,
    prefer_univers: bool = False,
) -> float:
    from app.scheduler import market_cache

    key = ticker.upper()
    if prefer_univers and univers is not None and key in univers.tickers:
        return float(univers.tickers[key].cours)
    snap = market_cache.peek()
    if snap is not None:
        for a in snap.actions:
            if a.ticker.upper() == key and a.dernier_cours > 0:
                return float(a.dernier_cours)
    if univers is not None and key in univers.tickers:
        return float(univers.tickers[key].cours)
    px = dernier_cours(key)
    if px is not None and px > 0:
        return float(px)
    return float(fallback)


def demarrer(body: EssaiDemarrerBody) -> EssaiEtatResponse:
    capital = float(body.capital)
    duree = int(body.duree_jours)
    if capital < 500:
        raise HTTPException(status_code=400, detail="Capital minimum 500 MAD")
    if duree < 14 or duree > 365:
        raise HTTPException(status_code=400, detail="Durée entre 14 et 365 jours")
    run = essai_creer(
        capital,
        duree,
        STRATEGIE_SWING,
        frais_pct=FRAIS_PCT,
        taux_cash_net_annuel=TAUX_CASH_NET_ANNUEL,
        socle_monetaire_pct=float(body.socle_monetaire_pct),
        risk_pct_par_trade=float(body.risk_pct_par_trade),
    )
    logger.info(
        "Essai Swing #%s démarré capital=%s duree=%s socle=%s%% risk=%s%%",
        run.id,
        capital,
        duree,
        body.socle_monetaire_pct,
        body.risk_pct_par_trade,
    )
    try:
        _appliquer_run(run, force=True)
    except Exception:  # noqa: BLE001
        logger.exception("Première application essai Swing en échec")
    return etat(inclure_termine=True)


def cloturer() -> EssaiEtatResponse:
    """Clôture l'essai actif en liquidant toutes les positions ouvertes nettes de frais."""
    run = essai_actif(STRATEGIE_SWING)
    if run is None:
        raise HTTPException(status_code=404, detail="Aucun essai actif")

    univers = analyser_univers()
    jour = univers.seance or as_casablanca(datetime.now(timezone.utc)).date()
    cash = float(run.cash)
    cash_socle = float(run.cash_socle or 0.0)
    frais_cum = float(run.frais_cumules or 0.0)
    interets_cum = float(run.interets_cumules or 0.0)
    dividendes_cum = float(run.dividendes_cumules or 0.0)
    n_clot = int(run.n_trades_clotures or 0)
    n_win = int(run.n_trades_gagnants or 0)

    held = essai_positions(run.id)
    events: list[dict] = []
    for p in held:
        px = _cours_ref(p.ticker, univers, p.avg_price)
        qty = float(p.quantity)
        fees = _fees(qty * px)
        proceeds = round(qty * px - fees, 2)
        cost_total = (
            float(p.cost_total) if p.cost_total is not None else round(qty * p.avg_price * (1.0 + FRAIS), 2)
        )
        pnl = round(proceeds - cost_total, 2)
        cash = round(cash + proceeds, 2)
        frais_cum = round(frais_cum + fees, 2)
        n_clot += 1
        if pnl > 0:
            n_win += 1
        events.append(
            {
                "jour": jour,
                "kind": "sell",
                "ticker": p.ticker,
                "quantity": qty,
                "price": px,
                "fees": fees,
                "cash_after": round(cash + cash_socle, 2),
                "raison": (
                    f"Liquidation manuelle de clôture sur {p.ticker} ({qty:.0f} × {px:.2f} MAD). "
                    f"Frais {fees:.2f} MAD · P&L net {pnl:+.2f} MAD."
                ),
            }
        )

    cash_total = round(cash + cash_socle, 2)
    if not events:
        events.append(
            {
                "jour": jour,
                "kind": "attente",
                "cash_after": cash_total,
                "raison": "Clôture manuelle de l'essai (aucune position ouverte).",
            }
        )

    nav_point = {
        "jour": jour,
        "nav": cash_total,
        "cash": cash_total,
        "valeur_titres": 0.0,
        "interets_cumules": interets_cum,
        "frais_cumules": frais_cum,
        "masi": univers.masi,
        "masi_mm50": univers.masi_mm50,
        "regime_haussier": univers.regime_haussier,
        "nb_positions": 0,
    }
    essai_sauver_etat(
        run,
        cash=cash,
        cash_socle=cash_socle,
        status="ended",
        dernier_jour=jour,
        interets_cumules=interets_cum,
        frais_cumules=frais_cum,
        dividendes_cumules=dividendes_cum,
        n_trades_clotures=n_clot,
        n_trades_gagnants=n_win,
        positions=[],
        pending_orders=[],
        nav_point=nav_point,
        evenements=events,
    )
    return etat(inclure_termine=True)


def reset() -> dict:
    essai_archiver_tout(STRATEGIE_SWING)
    return {"ok": True}


def etat(*, inclure_termine: bool = True) -> EssaiEtatResponse:
    run = essai_actif(STRATEGIE_SWING)
    if run is None and inclure_termine:
        run = essai_dernier(STRATEGIE_SWING)

    univers = analyser_univers()
    regime_live = EssaiRegimeLiveOut(
        seance=univers.seance.isoformat() if univers.seance else None,
        masi=univers.masi,
        masi_mm50=univers.masi_mm50,
        ecart_mm50_pct=univers.ecart_mm50_pct,
        regime_haussier=univers.regime_haussier,
        nb_liquides=univers.nb_liquides,
        nb_signaux_entree=univers.nb_signaux_entree,
        candidats=[
            EssaiCandidatLiveOut(
                ticker=c.ticker,
                nom=c.nom,
                cours=c.cours,
                mm20=c.mm20,
                mm50=c.mm50,
                mm100=c.mm100,
                roc60_pct=round(c.roc60 * 100.0, 2) if c.roc60 is not None else None,
                rsi14=c.rsi14,
                atr20_pct=c.atr20_pct,
                vol5_ratio=c.vol5_ratio,
                flash_score=c.flash_score,
                qualite_ammc=c.qualite_ammc,  # type: ignore[arg-type]
                adv20_mad=c.adv20_mad,
                seances_actives_20=c.seances_actives_20,
                eligible_tendance=c.eligible_tendance,
                motif=c.motif,
            )
            for c in univers.candidats_tries[:8]
        ],
    )

    if run is None:
        return EssaiEtatResponse(
            actif=False,
            run=None,
            positions=[],
            ordres_pending=[],
            nav_historique=[],
            evenements=[],
            regime_live=regime_live,
        )

    pos_rows = essai_positions(run.id)
    positions_out: list[EssaiPositionOut] = []
    val_titres = 0.0
    for p in pos_rows:
        qty = float(p.quantity)
        avg = float(p.avg_price)
        peak = float(p.peak_price) if p.peak_price is not None else avg
        cost_total = float(p.cost_total) if p.cost_total is not None else round(qty * avg * (1.0 + FRAIS), 2)
        cours = _cours_ref(p.ticker, univers, avg)
        valeur = round(qty * cours, 2)
        val_titres += valeur
        trailing_pct_actif = TRAILING_STOP_PCT if univers.regime_haussier else TRAILING_STOP_DEFENSIF_PCT
        stop_dur = round(avg * (1.0 - STOP_LOSS_PCT), 2)
        stop_suiveur = round(peak * (1.0 - trailing_pct_actif), 2)
        stop_price = max(stop_dur, stop_suiveur)
        pnl_lat = round(valeur - cost_total, 2)
        pnl_pct = round((pnl_lat / cost_total) * 100.0, 2) if cost_total > 0 else 0.0
        nom = univers.tickers[p.ticker].nom if p.ticker in univers.tickers else p.ticker
        positions_out.append(
            EssaiPositionOut(
                ticker=p.ticker,
                nom=nom,
                quantity=qty,
                avg_price=round(avg, 2),
                cost_total=round(cost_total, 2),
                peak_price=round(peak, 2),
                stop_price=stop_price,
                entry_date=p.entry_date.isoformat() if p.entry_date else None,
                bars_held=int(p.bars_held or 0),
                cours_actuel=round(cours, 2),
                valeur_actuelle=valeur,
                pnl_latent_mad=pnl_lat,
                pnl_latent_pct=pnl_pct,
            )
        )

    ordres_out = [
        EssaiOrdrePendingOut(
            id=o.id,
            signal_jour=o.signal_jour.isoformat(),
            side=o.side,  # type: ignore[arg-type]
            ticker=o.ticker,
            signal_close=round(o.signal_close, 2),
            roc60_pct=round(o.roc60 * 100.0, 2) if o.roc60 is not None else None,
            adv20_mad=round(o.adv20_mad, 0) if o.adv20_mad is not None else None,
            atr20=round(o.atr20, 4) if o.atr20 is not None else None,
            raison=o.raison,
        )
        for o in essai_pending_orders(run.id)
    ]

    nav_rows = essai_nav_historique(run.id)
    cap_init = float(run.capital_initial)
    masi_start = next((r.masi for r in nav_rows if r.masi and r.masi > 0), None)
    nav_out: list[EssaiNavPointOut] = []
    peak_nav = cap_init
    max_dd = 0.0
    for r in nav_rows:
        if r.nav > peak_nav:
            peak_nav = r.nav
        if peak_nav > 0:
            dd = (r.nav / peak_nav - 1.0) * 100.0
            if dd < max_dd:
                max_dd = dd
        nav_b100 = round((r.nav / cap_init) * 100.0, 2) if cap_init > 0 else 100.0
        masi_b100 = (
            round((r.masi / masi_start) * 100.0, 2)
            if (r.masi is not None and masi_start is not None and masi_start > 0)
            else None
        )
        nav_out.append(
            EssaiNavPointOut(
                jour=r.jour.isoformat(),
                nav=round(r.nav, 2),
                cash=round(r.cash, 2),
                valeur_titres=round(r.valeur_titres, 2),
                interets_cumules=round(r.interets_cumules or 0.0, 2),
                frais_cumules=round(r.frais_cumules or 0.0, 2),
                masi=round(r.masi, 2) if r.masi is not None else None,
                masi_mm50=round(r.masi_mm50, 2) if r.masi_mm50 is not None else None,
                regime_haussier=bool(r.regime_haussier),
                nb_positions=int(r.nb_positions or 0),
                nav_base100=nav_b100,
                masi_base100=masi_b100,
            )
        )

    cash_moteur = float(run.cash)
    cash_socle = float(run.cash_socle or 0.0)
    nav_actuelle = round(cash_socle + cash_moteur + val_titres, 2)
    if nav_actuelle > peak_nav:
        peak_nav = nav_actuelle
    if peak_nav > 0:
        dd_now = (nav_actuelle / peak_nav - 1.0) * 100.0
        if dd_now < max_dd:
            max_dd = dd_now

    pnl_mad = round(nav_actuelle - cap_init, 2)
    perf_pct = round((pnl_mad / cap_init) * 100.0, 2) if cap_init > 0 else 0.0

    masi_end = univers.masi if run.status == "active" else (nav_rows[-1].masi if nav_rows else univers.masi)
    masi_perf_pct: float | None = None
    alpha_pct: float | None = None
    if masi_start and masi_end and masi_start > 0:
        masi_perf_pct = round((masi_end / masi_start - 1.0) * 100.0, 2)
        alpha_pct = round(perf_pct - masi_perf_pct, 2)

    n_clot = int(run.n_trades_clotures or 0)
    n_win = int(run.n_trades_gagnants or 0)
    win_rate = round((n_win / n_clot) * 100.0, 1) if n_clot > 0 else None

    events_out = [
        EssaiEvenementOut(
            id=e.id,
            at=e.at.isoformat() + "Z",
            jour=e.jour.isoformat(),
            kind=e.kind,  # type: ignore[arg-type]
            ticker=e.ticker,
            quantity=e.quantity,
            price=e.price,
            fees=e.fees,
            cash_after=e.cash_after,
            raison=e.raison,
        )
        for e in essai_evenements(run.id)
    ]

    return EssaiEtatResponse(
        actif=run.status == "active",
        run=EssaiRunOut(
            id=run.id,
            startedAt=run.started_at.isoformat() + "Z",
            endsAt=run.ends_at.isoformat() + "Z",
            capitalInitial=round(cap_init, 2),
            cash=round(cash_moteur, 2),
            socleMonetairePct=round(float(run.socle_monetaire_pct or 0.0), 1),
            cashSocle=round(cash_socle, 2),
            riskPctParTrade=round(float(run.risk_pct_par_trade or RISK_PCT_DEFAUT), 2),
            dividendesCumules=round(float(run.dividendes_cumules or 0.0), 2),
            strategie=run.strategie,
            status=run.status,
            dernierJourApplique=run.dernier_jour_applique.isoformat()
            if run.dernier_jour_applique
            else None,
            fraisPct=round(float(run.frais_pct or FRAIS_PCT), 2),
            tauxCashNetAnnuel=round(float(run.taux_cash_net_annuel or TAUX_CASH_NET_ANNUEL), 2),
            interetsCumules=round(float(run.interets_cumules or 0.0), 2),
            fraisCumules=round(float(run.frais_cumules or 0.0), 2),
            nTradesClotures=n_clot,
            nTradesGagnants=n_win,
            winRatePct=win_rate,
            maxDrawdownPct=round(max_dd, 2),
            navActuelle=nav_actuelle,
            pnlMad=pnl_mad,
            performancePct=perf_pct,
            masiPerformancePct=masi_perf_pct,
            alphaPct=alpha_pct,
        ),
        positions=positions_out,
        ordres_pending=ordres_out,
        nav_historique=nav_out,
        evenements=events_out,
        regime_live=regime_live,
    )


def appliquer_tous(*, force: bool = False) -> None:
    run = essai_actif(STRATEGIE_SWING)
    if run is not None:
        _appliquer_run(run, force=force)


def appliquer_jour(*, force: bool = False, now_dt: datetime | None = None) -> EssaiEtatResponse | None:
    run = essai_actif(STRATEGIE_SWING)
    if run is None:
        return None
    return _appliquer_run(run, force=force, now_dt=now_dt)


def _exec_price_on_day(bar) -> float | None:
    if bar is None:
        return None
    if bar.ouverture is not None and bar.ouverture > 0:
        return float(bar.ouverture)
    if bar.cours_cloture > 0:
        return float(bar.cours_cloture)
    return None


def _bar_on_date(ticker: str, jour: date):
    from app.db import history_for

    pts = history_for(ticker, date_from=jour, date_to=jour)
    return pts[-1] if pts else None


def _appliquer_run(
    run,
    *,
    force: bool = False,
    now_dt: datetime | None = None,
) -> EssaiEtatResponse | None:
    """Cycle quotidien : T+1 -> Intérêts OPCVM -> Dividendes Total Return -> Stops -> Signaux J+1."""
    now = now_dt or datetime.now(timezone.utc)
    jour = trading_date_for(now)
    if jour is None:
        logger.info("Essai Swing: week-end, pas d'application")
        return etat(inclure_termine=True)

    if run.dernier_jour_applique == jour and not force:
        return etat(inclure_termine=True)

    is_new_day = run.dernier_jour_applique != jour
    had_previous_day = run.dernier_jour_applique is not None

    cash = float(run.cash)
    cash_socle = float(run.cash_socle or 0.0)
    risk_pct = float(run.risk_pct_par_trade or RISK_PCT_DEFAUT)
    interets_cum = float(run.interets_cumules or 0.0)
    frais_cum = float(run.frais_cumules or 0.0)
    dividendes_cum = float(run.dividendes_cumules or 0.0)
    n_clot = int(run.n_trades_clotures or 0)
    n_win = int(run.n_trades_gagnants or 0)

    held: list[dict] = [
        {
            "ticker": p.ticker.upper(),
            "quantity": float(p.quantity),
            "avg_price": float(p.avg_price),
            "peak_price": float(p.peak_price) if p.peak_price is not None else float(p.avg_price),
            "entry_date": p.entry_date,
            "cost_total": float(p.cost_total)
            if p.cost_total is not None
            else round(float(p.quantity) * float(p.avg_price) * (1.0 + FRAIS), 2),
            "bars_held": int(p.bars_held or 0),
        }
        for p in essai_positions(run.id)
    ]

    pending_rows = essai_pending_orders(run.id)
    kept_pending: list[dict] = []
    events: list[dict] = []
    sold_today: set[str] = set()

    # --- 1) Exécution des ordres T+1 programmés lors d'une séance antérieure (signal_jour < jour) ---
    for o in pending_rows:
        if o.signal_jour >= jour:
            if o.side == "sell":
                kept_pending.append(
                    {
                        "signal_jour": o.signal_jour,
                        "side": o.side,
                        "ticker": o.ticker,
                        "signal_close": o.signal_close,
                        "roc60": o.roc60,
                        "adv20_mad": o.adv20_mad,
                        "atr20": o.atr20,
                        "raison": o.raison,
                    }
                )
            continue

        bar_exec = _bar_on_date(o.ticker, jour)
        px = _exec_price_on_day(bar_exec)
        vol_ok = _turnover_mad(bar_exec) > 0

        if o.side == "sell":
            pos = next((p for p in held if p["ticker"] == o.ticker.upper()), None)
            if pos is None:
                continue
            if bar_exec is None or px is None or not vol_ok:
                kept_pending.append(
                    {
                        "signal_jour": o.signal_jour,
                        "side": "sell",
                        "ticker": o.ticker,
                        "signal_close": o.signal_close,
                        "roc60": o.roc60,
                        "adv20_mad": o.adv20_mad,
                        "atr20": o.atr20,
                        "raison": o.raison,
                    }
                )
                events.append(
                    {
                        "jour": jour,
                        "kind": "attente",
                        "ticker": o.ticker,
                        "cash_after": round(cash + cash_socle, 2),
                        "raison": (
                            f"Vente T+1 sur {o.ticker} reportée : aucun volume échangé le {jour} "
                            f"(signal du {o.signal_jour})."
                        ),
                    }
                )
                continue

            qty = pos["quantity"]
            fees = _fees(qty * px)
            proceeds = round(qty * px - fees, 2)
            cash = round(cash + proceeds, 2)
            frais_cum = round(frais_cum + fees, 2)
            n_clot += 1
            pnl = round(proceeds - pos["cost_total"], 2)
            if pnl > 0:
                n_win += 1
            held = [p for p in held if p["ticker"] != pos["ticker"]]
            sold_today.add(pos["ticker"])
            events.append(
                {
                    "jour": jour,
                    "kind": "sell",
                    "ticker": pos["ticker"],
                    "quantity": qty,
                    "price": px,
                    "fees": fees,
                    "cash_after": round(cash + cash_socle, 2),
                    "raison": (
                        f"Exécution T+1 vente {pos['ticker']} ({qty:.0f} × {px:.2f} MAD ; "
                        f"signal du {o.signal_jour} : {o.raison}). "
                        f"Frais {fees:.2f} MAD · P&L net {pnl:+.2f} MAD."
                    ),
                }
            )

        elif o.side == "buy":
            tk = o.ticker.upper()
            if tk in sold_today or any(p["ticker"] == tk for p in held) or len(held) >= MAX_POSITIONS:
                continue
            if bar_exec is None or px is None or not vol_ok:
                events.append(
                    {
                        "jour": jour,
                        "kind": "attente",
                        "ticker": tk,
                        "cash_after": round(cash + cash_socle, 2),
                        "raison": (
                            f"Ordre achat T+1 sur {tk} expiré : aucun volume à l'ouverture le {jour} "
                            f"(pas d'entrée forcée)."
                        ),
                    }
                )
                continue

            val_open = sum(
                p["quantity"] * _cours_ref(p["ticker"], None, p["avg_price"])
                for p in held
            )
            eq_moteur = cash + val_open
            nav_totale = eq_moteur + cash_socle
            floor = round(eq_moteur * CASH_FLOOR_PCT, 2)
            spendable = max(0.0, cash - floor)
            adv_ref = o.adv20_mad if (o.adv20_mad and o.adv20_mad > 0) else MIN_ADV20_MAD
            ticket_cap = _ticket_cap_atr(
                eq_moteur=eq_moteur,
                nav_totale=nav_totale,
                adv20_mad=adv_ref,
                atr20=o.atr20,
                price=px,
                risk_pct=risk_pct,
            )
            qty = _max_shares(min(spendable, ticket_cap), px)
            if qty < 1:
                events.append(
                    {
                        "jour": jour,
                        "kind": "attente",
                        "ticker": tk,
                        "cash_after": round(cash + cash_socle, 2),
                        "raison": (
                            f"Ordre achat T+1 sur {tk} non exécuté : cours {px:.2f} MAD incompatible "
                            f"avec le budget ATR/ADV20 ({ticket_cap:.0f} MAD)."
                        ),
                    }
                )
                continue

            fees = _fees(qty * px)
            cost = round(qty * px + fees, 2)
            if cash - cost < floor - 0.01:
                continue
            cash = round(cash - cost, 2)
            frais_cum = round(frais_cum + fees, 2)
            peak_init = max(px, float(bar_exec.cours_cloture or px))
            held.append(
                {
                    "ticker": tk,
                    "quantity": float(qty),
                    "avg_price": px,
                    "peak_price": peak_init,
                    "entry_date": jour,
                    "cost_total": cost,
                    "bars_held": 0,
                }
            )
            atr_note = f"ATR20 {o.atr20:.2f} · " if o.atr20 else ""
            events.append(
                {
                    "jour": jour,
                    "kind": "buy",
                    "ticker": tk,
                    "quantity": float(qty),
                    "price": px,
                    "fees": fees,
                    "cash_after": round(cash + cash_socle, 2),
                    "raison": (
                        f"Exécution T+1 achat {tk} : {qty} titres × {px:.2f} MAD ({atr_note}"
                        f"risque {risk_pct:.1f} %, signal du {o.signal_jour}). "
                        f"Stop dur -8 % ({px * (1.0 - STOP_LOSS_PCT):.2f}) · Frais {fees:.2f} MAD."
                    ),
                }
            )

    # --- 2) Rémunération quotidienne OPCVM Monétaire (+1,84 % net/an) sur socle + cash libre ---
    if is_new_day and had_previous_day:
        gain_moteur = round(cash * DAILY_CASH_RATE, 2) if cash > 0 else 0.0
        gain_socle = round(cash_socle * DAILY_CASH_RATE, 2) if cash_socle > 0 else 0.0
        if gain_moteur > 0:
            cash = round(cash + gain_moteur, 2)
            interets_cum = round(interets_cum + gain_moteur, 2)
        if gain_socle > 0:
            cash_socle = round(cash_socle + gain_socle, 2)
            interets_cum = round(interets_cum + gain_socle, 2)

    # --- 2b) Dividendes Total Return (crédit net + ajustement du stop le jour du détachement) ---
    if is_new_day:
        dividendes_map = _charger_dividendes()
        jour_iso = jour.isoformat()
        for p in held:
            if p["entry_date"] is None or p["entry_date"] >= jour:
                continue
            div = dividendes_map.get((p["ticker"], jour_iso))
            if div is None:
                continue
            brut = float(div.get("montant_brut") or 0.0)
            if brut <= 0:
                continue
            ras = float(div.get("ras_pct", 10.0 if jour.year >= 2027 else 11.25))
            div_net = round(p["quantity"] * brut * (1.0 - ras / 100.0), 2)
            cash = round(cash + div_net, 2)
            dividendes_cum = round(dividendes_cum + div_net, 2)
            p["avg_price"] = round(max(0.01, p["avg_price"] - brut), 2)
            p["peak_price"] = round(max(0.01, p["peak_price"] - brut), 2)
            events.append(
                {
                    "jour": jour,
                    "kind": "attente",
                    "ticker": p["ticker"],
                    "cash_after": round(cash + cash_socle, 2),
                    "raison": (
                        f"Détachement dividende {p['ticker']} : +{div_net:.2f} MAD nets encaissés "
                        f"({brut:.2f} MAD brut × {p['quantity']:.0f}, RAS {ras:.2f} %). "
                        f"Stops ajustés de -{brut:.2f} MAD (Total Return)."
                    ),
                }
            )

    # --- 3) Analyse univers & mise à jour des positions ---
    univers = analyser_univers(as_of_date=jour)
    for p in held:
        cours_now = _cours_ref(p["ticker"], univers, p["avg_price"], prefer_univers=True)
        if cours_now > p["peak_price"]:
            p["peak_price"] = cours_now
        if is_new_day and p["entry_date"] is not None and p["entry_date"] < jour:
            p["bars_held"] += 1

    # --- 4) Vérification d'échéance de l'essai ---
    ends = run.ends_at
    ends_cmp = ends.replace(tzinfo=timezone.utc) if ends.tzinfo is None else ends
    if now > ends_cmp:
        for p in held:
            px = _cours_ref(p["ticker"], univers, p["avg_price"], prefer_univers=True)
            qty = p["quantity"]
            fees = _fees(qty * px)
            proceeds = round(qty * px - fees, 2)
            cash = round(cash + proceeds, 2)
            frais_cum = round(frais_cum + fees, 2)
            n_clot += 1
            pnl = round(proceeds - p["cost_total"], 2)
            if pnl > 0:
                n_win += 1
            events.append(
                {
                    "jour": jour,
                    "kind": "sell",
                    "ticker": p["ticker"],
                    "quantity": qty,
                    "price": px,
                    "fees": fees,
                    "cash_after": round(cash + cash_socle, 2),
                    "raison": (
                        f"Liquidation automatique de fin d'essai sur {p['ticker']} ({qty:.0f} × {px:.2f} MAD). "
                        f"Frais {fees:.2f} MAD · P&L net {pnl:+.2f} MAD."
                    ),
                }
            )
        cash_total = round(cash + cash_socle, 2)
        nav_fin = {
            "jour": jour,
            "nav": cash_total,
            "cash": cash_total,
            "valeur_titres": 0.0,
            "interets_cumules": interets_cum,
            "frais_cumules": frais_cum,
            "masi": univers.masi,
            "masi_mm50": univers.masi_mm50,
            "regime_haussier": univers.regime_haussier,
            "nb_positions": 0,
        }
        if not events:
            events.append(
                {
                    "jour": jour,
                    "kind": "attente",
                    "cash_after": cash_total,
                    "raison": "Fin de la période d'essai — clôture automatique.",
                }
            )
        essai_sauver_etat(
            run,
            cash=cash,
            cash_socle=cash_socle,
            status="ended",
            dernier_jour=jour,
            interets_cumules=interets_cum,
            frais_cumules=frais_cum,
            dividendes_cumules=dividendes_cum,
            n_trades_clotures=n_clot,
            n_trades_gagnants=n_win,
            positions=[],
            pending_orders=[],
            nav_point=nav_fin,
            evenements=events,
        )
        return etat(inclure_termine=True)

    # --- 5) Marquage NAV quotidien & Génération des signaux EOD pour J+1 ---
    valeur_titres = round(
        sum(
            p["quantity"] * _cours_ref(p["ticker"], univers, p["avg_price"], prefer_univers=True)
            for p in held
        ),
        2,
    )
    cash_total = round(cash + cash_socle, 2)
    nav = round(cash_total + valeur_titres, 2)
    nav_point = {
        "jour": jour,
        "nav": nav,
        "cash": cash_total,
        "valeur_titres": valeur_titres,
        "interets_cumules": interets_cum,
        "frais_cumules": frais_cum,
        "masi": univers.masi,
        "masi_mm50": univers.masi_mm50,
        "regime_haussier": univers.regime_haussier,
        "nb_positions": len(held),
    }

    pending_sells_tickers = {o["ticker"] for o in kept_pending if o["side"] == "sell"}
    for p in held:
        tk = p["ticker"]
        if tk in pending_sells_tickers:
            continue
        info = univers.tickers.get(tk)
        if info is None or info.bar_du_jour is None or _turnover_mad(info.bar_du_jour) <= 0:
            continue
        close_j = float(info.bar_du_jour.cours_cloture)
        trailing_pct_actif = TRAILING_STOP_PCT if univers.regime_haussier else TRAILING_STOP_DEFENSIF_PCT
        stop_dur = p["avg_price"] * (1.0 - STOP_LOSS_PCT)
        stop_suiveur = p["peak_price"] * (1.0 - trailing_pct_actif)
        motif_sortie: str | None = None
        if close_j < stop_dur:
            motif_sortie = f"Stop-Loss -8 % déclenché ({close_j:.2f} < {stop_dur:.2f} MAD)"
        elif close_j < stop_suiveur:
            if univers.regime_haussier:
                motif_sortie = (
                    f"Trailing Stop -12 % depuis pic {p['peak_price']:.2f} "
                    f"({close_j:.2f} < {stop_suiveur:.2f} MAD)"
                )
            else:
                motif_sortie = (
                    f"Trailing Stop défensif -6 % (MASI < MM50) depuis pic {p['peak_price']:.2f} "
                    f"({close_j:.2f} < {stop_suiveur:.2f} MAD)"
                )
        elif info.mm20 is not None and info.mm50 is not None and info.mm20 < info.mm50:
            motif_sortie = f"Cassure tendance MM20 ({info.mm20:.2f}) < MM50 ({info.mm50:.2f})"
        elif (
            p["bars_held"] >= TIME_STOP_SEANCES
            and p["avg_price"] > 0
            and (close_j / p["avg_price"] - 1.0) < TIME_STOP_GAIN_MIN_PCT
        ):
            perf_lat = (close_j / p["avg_price"] - 1.0) * 100.0
            motif_sortie = (
                f"Time Stop {TIME_STOP_SEANCES}j (capital mort : {p['bars_held']} séances, "
                f"{perf_lat:+.1f} % < +2 %)"
            )

        if motif_sortie is not None:
            kept_pending.append(
                {
                    "signal_jour": jour,
                    "side": "sell",
                    "ticker": tk,
                    "signal_close": close_j,
                    "roc60": info.roc60,
                    "adv20_mad": info.adv20_mad,
                    "atr20": info.atr20,
                    "raison": motif_sortie,
                }
            )
            events.append(
                {
                    "jour": jour,
                    "kind": "attente",
                    "ticker": tk,
                    "cash_after": cash_total,
                    "raison": f"Ordre vente T+1 programmé sur {tk} : {motif_sortie}.",
                }
            )

    pending_sells_count = sum(1 for o in kept_pending if o["side"] == "sell")
    slots_libres = MAX_POSITIONS - (len(held) - pending_sells_count)
    held_tickers = {p["ticker"] for p in held}
    has_pending_buy = any(o["side"] == "buy" for o in kept_pending)

    if slots_libres > 0 and not has_pending_buy:
        if univers.regime_haussier:
            eq_moteur = cash + valeur_titres
            floor = round(eq_moteur * CASH_FLOOR_PCT, 2)
            spendable = max(0.0, cash - floor)
            chosen: _TickerAnalysis | None = None
            for cand in univers.candidats_tries:
                if not cand.eligible_tendance:
                    continue
                if cand.ticker in held_tickers or cand.ticker in sold_today:
                    continue
                ticket_cap = _ticket_cap_atr(
                    eq_moteur=eq_moteur,
                    nav_totale=nav,
                    adv20_mad=cand.adv20_mad,
                    atr20=cand.atr20,
                    price=cand.cours,
                    risk_pct=risk_pct,
                )
                if _max_shares(min(spendable, ticket_cap), cand.cours) >= 1:
                    chosen = cand
                    break
            if chosen is not None:
                roc_txt = f"{chosen.roc60 * 100:+.1f} %" if chosen.roc60 is not None else "n/d"
                atr_txt = f"ATR {chosen.atr20_pct:.1f} %" if chosen.atr20_pct is not None else "ATR n/d"
                flash_txt = f"Flash {chosen.flash_score:.1f} · " if chosen.flash_score is not None else ""
                raison_buy = (
                    f"Régime MASI > MM50 · {chosen.ticker} > MM20 > MM50 > MM100 · "
                    f"{flash_txt}ROC60 {roc_txt} · {atr_txt} · ADV20 {chosen.adv20_mad:,.0f} MAD"
                ).replace(",", " ")
                kept_pending.append(
                    {
                        "signal_jour": jour,
                        "side": "buy",
                        "ticker": chosen.ticker,
                        "signal_close": chosen.cours,
                        "roc60": chosen.roc60,
                        "adv20_mad": chosen.adv20_mad,
                        "atr20": chosen.atr20,
                        "raison": raison_buy,
                    }
                )
                events.append(
                    {
                        "jour": jour,
                        "kind": "attente",
                        "ticker": chosen.ticker,
                        "cash_after": cash_total,
                        "raison": f"Ordre achat T+1 programmé sur {chosen.ticker} (prochaine ouverture) : {raison_buy}.",
                    }
                )
            elif not events:
                resume_scan = _resume_scanner_jour(univers)
                events.append(
                    {
                        "jour": jour,
                        "kind": "attente",
                        "cash_after": cash_total,
                        "raison": (
                            f"Régime haussier (MASI {univers.masi:.2f} > MM50 {univers.masi_mm50:.2f}), "
                            f"mais aucun candidat finançable. {resume_scan}".strip()
                        )
                        if (univers.masi and univers.masi_mm50)
                        else "Aucun candidat liquide finançable ce jour.",
                    }
                )
        elif not events:
            if univers.masi is not None and univers.masi_mm50 is not None:
                ecart_txt = (
                    f" ({univers.ecart_mm50_pct:+.2f} %)"
                    if univers.ecart_mm50_pct is not None
                    else ""
                )
                resume_scan = _resume_scanner_jour(univers)
                events.append(
                    {
                        "jour": jour,
                        "kind": "attente",
                        "cash_after": cash_total,
                        "raison": (
                            f"Régime défensif : MASI ({univers.masi:.2f}) sous sa MM50 ({univers.masi_mm50:.2f}){ecart_txt}. "
                            f"Achats bloqués — trésorerie ({cash_total:.2f} MAD) protégée en OPCVM Monétaire "
                            f"(+{TAUX_CASH_NET_ANNUEL:.2f} % net/an). {resume_scan}".strip()
                        ),
                    }
                )
            else:
                events.append(
                    {
                        "jour": jour,
                        "kind": "attente",
                        "cash_after": cash_total,
                        "raison": "Historique MASI < 50 séances : achats bloqués par sécurité, cash rémunéré en OPCVM Monétaire.",
                    }
                )
    elif not events:
        detail_pos = ", ".join(p["ticker"] for p in held) if held else "aucune"
        events.append(
            {
                "jour": jour,
                "kind": "attente",
                "cash_after": cash_total,
                "raison": (
                    f"Suivi Swing ({len(held)}/{MAX_POSITIONS} lignes : {detail_pos}). "
                    f"NAV {nav:.2f} MAD · Socle {cash_socle:.2f} MAD · Intérêts +{interets_cum:.2f} MAD · "
                    f"Div. +{dividendes_cum:.2f} MAD."
                ),
            }
        )

    essai_sauver_etat(
        run,
        cash=cash,
        cash_socle=cash_socle,
        dernier_jour=jour,
        interets_cumules=interets_cum,
        frais_cumules=frais_cum,
        dividendes_cumules=dividendes_cum,
        n_trades_clotures=n_clot,
        n_trades_gagnants=n_win,
        positions=held,
        pending_orders=kept_pending,
        nav_point=nav_point,
        evenements=events,
    )
    return etat(inclure_termine=True)
