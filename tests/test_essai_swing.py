"""Tests unitaires complets pour le moteur Essai Swing Liquide MASI (`swing_masi`)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.db import (
    _session,
    _upsert_daily,
    _upsert_index,
    essai_actif,
    essai_creer,
    essai_positions,
    init_db,
)
from app.essai import DAILY_CASH_RATE, FRAIS, _appliquer_run, etat
from app.main import app
from app.scheduler import market_cache


def _weekdays(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


@pytest.fixture(autouse=True)
def _cleanup_db_after_test():
    yield
    Session = _session()
    with Session() as session:
        for tbl in (
            "daily_bars",
            "indices_historique",
            "essai_ordres_pending",
            "essai_nav_historique",
            "essai_evenements",
            "essai_positions",
            "essai_runs",
        ):
            session.execute(text(f"DELETE FROM {tbl}"))
        session.commit()
    market_cache.clear()


def _trending_prices(n: int, start: float = 100.0) -> list[float]:
    """Tendance haussière réaliste avec respirations pour garder RSI(14) autour de 60-68 (< 75)."""
    px = start
    out: list[float] = []
    for i in range(n):
        if i > 0:
            px += -0.9 if i % 3 == 0 else 0.9
        out.append(round(px, 2))
    return out


def _seed_univers(
    days: list[date],
    *,
    masi_trend: str = "up",
    ticker: str = "ATW",
    stock_prices: list[float] | None = None,
    volume_mad: float = 1_500_000.0,
) -> None:
    init_db()
    market_cache.clear()
    Session = _session()
    with Session() as session:
        for tbl in (
            "daily_bars",
            "indices_historique",
            "essai_ordres_pending",
            "essai_nav_historique",
            "essai_evenements",
            "essai_positions",
            "essai_runs",
        ):
            session.execute(text(f"DELETE FROM {tbl}"))
        session.commit()

        n = len(days)
        for i, d in enumerate(days):
            if masi_trend == "up":
                m_val = 15000.0 + i * 20.0
            else:
                m_val = 18000.0 - i * 25.0
            _upsert_index(
                session,
                code="MASI",
                day=d,
                valeur=m_val,
                variation=0.1 if masi_trend == "up" else -0.1,
                source="test",
                updated_at=datetime(2026, 1, 1, 16, 0),
            )
            px = stock_prices[i] if stock_prices is not None else _trending_prices(n)[i]
            _upsert_daily(
                session,
                ticker=ticker,
                day=d,
                cours=px,
                variation=0.5,
                ouverture=px,
                plus_haut=px,
                plus_bas=px,
                volume=volume_mad,
                capitalisation=None,
                source="test",
                updated_at=datetime(2026, 1, 1, 16, 0),
            )
        session.commit()


def test_demarrage_programme_ordre_t1_sans_execution_immediate():
    days = _weekdays(date(2026, 1, 5), 110)
    _seed_univers(days, masi_trend="up", ticker="ATW", volume_mad=1_500_000.0)

    run = essai_creer(15000.0, 90, socle_monetaire_pct=0.0)
    j = days[-1]
    res = _appliquer_run(run, force=True, now_dt=datetime(j.year, j.month, j.day, 16, 5, tzinfo=timezone.utc))
    assert res is not None
    assert res.actif is True
    assert res.run is not None
    assert res.run.cash == 15000.0
    assert len(res.positions) == 0  # Pas d'exécution immédiate à la clôture J
    assert len(res.ordres_pending) == 1
    assert res.ordres_pending[0].side == "buy"
    assert res.ordres_pending[0].ticker == "ATW"
    assert res.ordres_pending[0].signal_jour == j.isoformat()


def test_execution_t1_ouverture_et_frais_060():
    days = _weekdays(date(2026, 1, 5), 112)
    _seed_univers(days[:-1], masi_trend="up", ticker="ATW", volume_mad=1_500_000.0)

    j = days[-2]
    j1 = days[-1]

    run = essai_creer(15000.0, 90, socle_monetaire_pct=0.0)
    res_j = _appliquer_run(run, force=True, now_dt=datetime(j.year, j.month, j.day, 16, 5, tzinfo=timezone.utc))
    assert res_j is not None and len(res_j.ordres_pending) == 1

    # Ajouter la séance J+1 avec une ouverture distincte (160.0 MAD) et clôture 162.0
    Session = _session()
    with Session() as session:
        _upsert_index(
            session,
            code="MASI",
            day=j1,
            valeur=18000.0,
            variation=0.2,
            source="test",
            updated_at=datetime(2026, 6, 1, 16, 0),
        )
        _upsert_daily(
            session,
            ticker="ATW",
            day=j1,
            cours=162.0,
            variation=1.0,
            ouverture=160.0,
            plus_haut=163.0,
            plus_bas=159.0,
            volume=1_500_000.0,
            capitalisation=None,
            source="test",
            updated_at=datetime(2026, 6, 1, 16, 0),
        )
        session.commit()

    run = essai_actif()
    assert run is not None
    res_j1 = _appliquer_run(run, force=False, now_dt=datetime(j1.year, j1.month, j1.day, 16, 5, tzinfo=timezone.utc))
    assert res_j1 is not None
    assert len(res_j1.positions) == 1
    pos = res_j1.positions[0]
    assert pos.ticker == "ATW"
    assert pos.avg_price == 160.0  # Exécuté à l'ouverture de J+1
    expected_fees = round(pos.quantity * 160.0 * FRAIS, 2)
    assert res_j1.run is not None
    assert res_j1.run.fraisCumules == expected_fees
    assert res_j1.run.interetsCumules > 0  # Cash rémunéré sur J -> J+1


def test_regime_defensif_bloque_achats_et_credite_interets():
    days = _weekdays(date(2026, 1, 5), 112)
    _seed_univers(days[:-1], masi_trend="down", ticker="ATW", volume_mad=1_500_000.0)

    j = days[-2]
    j1 = days[-1]
    run = essai_creer(15000.0, 90, socle_monetaire_pct=0.0)
    res_j = _appliquer_run(run, force=True, now_dt=datetime(j.year, j.month, j.day, 16, 5, tzinfo=timezone.utc))
    assert res_j is not None
    assert res_j.regime_live is not None and res_j.regime_live.regime_haussier is False
    assert len(res_j.ordres_pending) == 0

    Session = _session()
    with Session() as session:
        _upsert_index(
            session,
            code="MASI",
            day=j1,
            valeur=14000.0,
            variation=-0.5,
            source="test",
            updated_at=datetime(2026, 6, 1, 16, 0),
        )
        _upsert_daily(
            session,
            ticker="ATW",
            day=j1,
            cours=160.0,
            variation=0.0,
            ouverture=160.0,
            plus_haut=160.0,
            plus_bas=160.0,
            volume=1_500_000.0,
            capitalisation=None,
            source="test",
            updated_at=datetime(2026, 6, 1, 16, 0),
        )
        session.commit()

    run = essai_actif()
    assert run is not None
    res_j1 = _appliquer_run(run, force=False, now_dt=datetime(j1.year, j1.month, j1.day, 16, 5, tzinfo=timezone.utc))
    assert res_j1 is not None and res_j1.run is not None
    expected_gain = round(15000.0 * DAILY_CASH_RATE, 2)
    assert res_j1.run.interetsCumules == expected_gain
    assert res_j1.run.cash == round(15000.0 + expected_gain, 2)
    assert len(res_j1.positions) == 0


def test_zero_annulation_et_report_vente_si_volume_nul_puis_execution_j2():
    days = _weekdays(date(2026, 1, 5), 115)
    base = _trending_prices(112)
    last_px = base[-1]
    prices = base + [round(last_px * 0.85, 2), round(last_px * 0.84, 2), round(last_px * 0.83, 2)]
    _seed_univers(days[:113], masi_trend="up", ticker="ATW", stock_prices=prices[:113], volume_mad=1_500_000.0)

    j_buy_sig = days[110]
    j_buy_fill = days[111]
    j_stop = days[112]
    j_vol0 = days[113]
    j_exec = days[114]

    run = essai_creer(15000.0, 90)
    _appliquer_run(run, force=True, now_dt=datetime(j_buy_sig.year, j_buy_sig.month, j_buy_sig.day, 16, 5, tzinfo=timezone.utc))
    run = essai_actif()
    assert run is not None
    r_fill = _appliquer_run(run, force=False, now_dt=datetime(j_buy_fill.year, j_buy_fill.month, j_buy_fill.day, 16, 5, tzinfo=timezone.utc))
    assert r_fill is not None and len(r_fill.positions) == 1

    # Chute > -8 % en j_stop
    Session = _session()
    with Session() as session:
        _upsert_index(session, code="MASI", day=j_stop, valeur=18000.0, variation=0.0, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        _upsert_daily(session, ticker="ATW", day=j_stop, cours=prices[112], variation=-15.0, ouverture=last_px, plus_haut=last_px, plus_bas=prices[112], volume=1_500_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        session.commit()

    run = essai_actif()
    assert run is not None
    r_stop = _appliquer_run(run, force=False, now_dt=datetime(j_stop.year, j_stop.month, j_stop.day, 16, 5, tzinfo=timezone.utc))
    assert r_stop is not None
    assert any(o.side == "sell" and o.ticker == "ATW" and "Stop-Loss -8 %" in o.raison for o in r_stop.ordres_pending)

    # Jour j_vol0 : pas de volume (volume=0) -> pas d'annulation, vente reportée
    with Session() as session:
        _upsert_index(session, code="MASI", day=j_vol0, valeur=18050.0, variation=0.1, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        _upsert_daily(session, ticker="ATW", day=j_vol0, cours=prices[113], variation=0.0, ouverture=None, plus_haut=None, plus_bas=None, volume=0.0, capitalisation=None, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        session.commit()

    run = essai_actif()
    assert run is not None
    r_vol0 = _appliquer_run(run, force=False, now_dt=datetime(j_vol0.year, j_vol0.month, j_vol0.day, 16, 5, tzinfo=timezone.utc))
    assert r_vol0 is not None
    assert len(r_vol0.positions) == 1  # Position toujours gardée !
    assert len(r_vol0.ordres_pending) == 1
    assert any("reportée" in e.raison for e in r_vol0.evenements)

    # Jour j_exec : le volume revient -> vente exécutée
    with Session() as session:
        _upsert_index(session, code="MASI", day=j_exec, valeur=18100.0, variation=0.2, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        _upsert_daily(session, ticker="ATW", day=j_exec, cours=prices[114], variation=-0.8, ouverture=115.5, plus_haut=118.0, plus_bas=115.0, volume=1_500_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        session.commit()

    run = essai_actif()
    assert run is not None
    r_exec = _appliquer_run(run, force=False, now_dt=datetime(j_exec.year, j_exec.month, j_exec.day, 16, 5, tzinfo=timezone.utc))
    assert r_exec is not None
    assert len(r_exec.positions) == 0
    assert r_exec.run is not None and r_exec.run.nTradesClotures == 1
    assert any(e.kind == "sell" and e.price == 115.5 for e in r_exec.evenements)


def test_trailing_stop_12_et_cloture_reset_api():
    days = _weekdays(date(2026, 1, 5), 115)
    base = _trending_prices(112)
    # Pic à 200 puis baisse de 13 % à 174 (au-dessus du Stop-Loss -8 % de base[-1], mais sous Trailing -12 % de 200 = 176 !)
    _seed_univers(days[:112], masi_trend="up", ticker="ATW", stock_prices=base, volume_mad=1_500_000.0)

    j_sig = days[110]
    j_fill = days[111]
    j_peak = days[112]
    j_trail = days[113]

    run = essai_creer(15000.0, 90)
    _appliquer_run(run, force=True, now_dt=datetime(j_sig.year, j_sig.month, j_sig.day, 16, 5, tzinfo=timezone.utc))
    _appliquer_run(essai_actif(), force=False, now_dt=datetime(j_fill.year, j_fill.month, j_fill.day, 16, 5, tzinfo=timezone.utc))

    Session = _session()
    with Session() as session:
        _upsert_index(session, code="MASI", day=j_peak, valeur=18000.0, variation=1.0, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        _upsert_daily(session, ticker="ATW", day=j_peak, cours=200.0, variation=20.0, ouverture=156.0, plus_haut=200.0, plus_bas=156.0, volume=1_500_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        session.commit()
    _appliquer_run(essai_actif(), force=False, now_dt=datetime(j_peak.year, j_peak.month, j_peak.day, 16, 5, tzinfo=timezone.utc))

    with Session() as session:
        _upsert_index(session, code="MASI", day=j_trail, valeur=18010.0, variation=0.05, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        _upsert_daily(session, ticker="ATW", day=j_trail, cours=174.0, variation=-13.0, ouverture=195.0, plus_haut=195.0, plus_bas=174.0, volume=1_500_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        session.commit()
    r_trail = _appliquer_run(essai_actif(), force=False, now_dt=datetime(j_trail.year, j_trail.month, j_trail.day, 16, 5, tzinfo=timezone.utc))
    assert r_trail is not None
    assert any("Trailing Stop -12 %" in o.raison for o in r_trail.ordres_pending)

    # Tester clôture manuelle via API (liquide la position ouverte avec frais) puis reset
    with TestClient(app) as client:
        res_close = client.post("/essai/cloturer")
        assert res_close.status_code == 200
        body = res_close.json()
        assert body["actif"] is False
        assert body["run"]["status"] == "ended"
        assert len(body["positions"]) == 0
        assert body["run"]["nTradesClotures"] == 1
        assert len(essai_positions(body["run"]["id"])) == 0

        res_reset = client.post("/essai/reset")
        assert res_reset.status_code == 200
        res_get = client.get("/essai")
        assert res_get.status_code == 200
        assert res_get.json()["run"] is None
        assert res_get.json()["regime_live"] is not None


def test_bipoche_60_40_sanctuarise_le_socle():
    days = _weekdays(date(2026, 1, 5), 112)
    _seed_univers(days[:-1], masi_trend="up", ticker="ATW", volume_mad=2_000_000.0)
    j = days[-2]
    j1 = days[-1]

    run = essai_creer(15000.0, 90, socle_monetaire_pct=60.0, risk_pct_par_trade=1.5)
    assert run.cash_socle == 9000.0
    assert run.cash == 6000.0

    _appliquer_run(run, force=True, now_dt=datetime(j.year, j.month, j.day, 16, 5, tzinfo=timezone.utc))

    Session = _session()
    with Session() as session:
        _upsert_index(session, code="MASI", day=j1, valeur=18000.0, variation=0.2, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        _upsert_daily(session, ticker="ATW", day=j1, cours=130.0, variation=0.0, ouverture=130.0, plus_haut=131.0, plus_bas=129.0, volume=2_000_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        session.commit()

    res = _appliquer_run(essai_actif(), force=False, now_dt=datetime(j1.year, j1.month, j1.day, 16, 5, tzinfo=timezone.utc))
    assert res is not None and res.run is not None
    assert len(res.positions) == 1
    # Le socle 9 000 MAD n'a jamais été entamé et a même gagné les intérêts OPCVM du jour !
    expected_socle = round(9000.0 + round(9000.0 * DAILY_CASH_RATE, 2), 2)
    assert res.run.cashSocle == expected_socle
    assert res.run.interetsCumules > round(9000.0 * DAILY_CASH_RATE, 2)


def test_volatility_sizing_atr_reduit_taille_si_volatil():
    days = _weekdays(date(2026, 1, 5), 112)
    prices = _trending_prices(112)

    def _run_with_range(spread: float) -> float:
        init_db()
        market_cache.clear()
        Session = _session()
        with Session() as session:
            for tbl in ("daily_bars", "indices_historique", "essai_ordres_pending", "essai_nav_historique", "essai_evenements", "essai_positions", "essai_runs"):
                session.execute(text(f"DELETE FROM {tbl}"))
            for i, d in enumerate(days[:-1]):
                _upsert_index(session, code="MASI", day=d, valeur=15000.0 + i * 20.0, variation=0.1, source="test", updated_at=datetime(2026, 1, 1, 16, 0))
                px = prices[i]
                _upsert_daily(session, ticker="ATW", day=d, cours=px, variation=0.3, ouverture=px, plus_haut=px + spread, plus_bas=max(1.0, px - spread), volume=5_000_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 1, 1, 16, 0))
            session.commit()

        j = days[-2]
        j1 = days[-1]
        run = essai_creer(20000.0, 90, socle_monetaire_pct=0.0, risk_pct_par_trade=1.5)
        _appliquer_run(run, force=True, now_dt=datetime(j.year, j.month, j.day, 16, 5, tzinfo=timezone.utc))
        with Session() as session:
            _upsert_index(session, code="MASI", day=j1, valeur=18000.0, variation=0.2, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
            _upsert_daily(session, ticker="ATW", day=j1, cours=130.0, variation=0.0, ouverture=130.0, plus_haut=130.0 + spread, plus_bas=130.0 - spread, volume=5_000_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
            session.commit()
        res = _appliquer_run(essai_actif(), force=False, now_dt=datetime(j1.year, j1.month, j1.day, 16, 5, tzinfo=timezone.utc))
        assert res is not None and len(res.positions) == 1
        return res.positions[0].quantity

    qty_calme = _run_with_range(0.5)
    qty_volatile = _run_with_range(12.0)
    assert qty_volatile < qty_calme


def test_dividende_total_return_evite_faux_stop(monkeypatch):
    days = _weekdays(date(2026, 1, 5), 114)
    _seed_univers(days[:112], masi_trend="up", ticker="CSR", volume_mad=2_000_000.0)
    j_sig = days[110]
    j_fill = days[111]
    j_div = days[112]

    run = essai_creer(15000.0, 90, socle_monetaire_pct=0.0, risk_pct_par_trade=2.0)
    _appliquer_run(run, force=True, now_dt=datetime(j_sig.year, j_sig.month, j_sig.day, 16, 5, tzinfo=timezone.utc))

    Session = _session()
    with Session() as session:
        _upsert_index(session, code="MASI", day=j_fill, valeur=18000.0, variation=0.2, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        _upsert_daily(session, ticker="CSR", day=j_fill, cours=100.0, variation=0.0, ouverture=100.0, plus_haut=101.0, plus_bas=99.0, volume=2_000_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        session.commit()
    res_fill = _appliquer_run(essai_actif(), force=False, now_dt=datetime(j_fill.year, j_fill.month, j_fill.day, 16, 5, tzinfo=timezone.utc))
    assert res_fill is not None and len(res_fill.positions) == 1
    qty = res_fill.positions[0].quantity

    # Détachement d'un dividende de 10 MAD (10 % > Stop -8 % !) : le cours baisse de 100 -> 90
    monkeypatch.setattr(
        "app.essai._charger_dividendes",
        lambda: {("CSR", j_div.isoformat()): {"ticker": "CSR", "date_detachement": j_div.isoformat(), "montant_brut": 10.0, "ras_pct": 10.0}},
    )
    with Session() as session:
        _upsert_index(session, code="MASI", day=j_div, valeur=18050.0, variation=0.2, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        _upsert_daily(session, ticker="CSR", day=j_div, cours=90.0, variation=-10.0, ouverture=90.0, plus_haut=91.0, plus_bas=89.5, volume=2_000_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        session.commit()

    res_div = _appliquer_run(essai_actif(), force=False, now_dt=datetime(j_div.year, j_div.month, j_div.day, 16, 5, tzinfo=timezone.utc))
    assert res_div is not None and res_div.run is not None
    assert res_div.run.dividendesCumules == round(qty * 10.0 * 0.90, 2)
    assert res_div.positions[0].avg_price == 90.0
    # Aucun faux Stop-Loss déclenché malgré -10 % sur le cours brut !
    assert not any(o.side == "sell" and o.ticker == "CSR" for o in res_div.ordres_pending)


def test_filtre_fondamental_ammc_bloque_titre_exclu(monkeypatch):
    days = _weekdays(date(2026, 1, 5), 110)
    _seed_univers(days, masi_trend="up", ticker="SAM", volume_mad=1_500_000.0)
    monkeypatch.setattr("app.essai._charger_fondamentaux", lambda: {"SAM": "Liquidation judiciaire"})

    run = essai_creer(15000.0, 90, socle_monetaire_pct=60.0)
    j = days[-1]
    res = _appliquer_run(run, force=True, now_dt=datetime(j.year, j.month, j.day, 16, 5, tzinfo=timezone.utc))
    assert res is not None
    assert len(res.ordres_pending) == 0
    assert res.regime_live is not None
    assert any(c.ticker == "SAM" and c.qualite_ammc == "exclu" for c in res.regime_live.candidats)


def test_score_flash_departage_candidats_par_volume():
    days = _weekdays(date(2026, 1, 5), 110)
    prices = _trending_prices(110)
    _seed_univers(days, masi_trend="up", ticker="ATW", stock_prices=prices, volume_mad=1_500_000.0)

    Session = _session()
    with Session() as session:
        for i, d in enumerate(days):
            vol = 3_000_000.0 if i >= len(days) - 5 else 1_500_000.0
            _upsert_daily(
                session,
                ticker="BCP",
                day=d,
                cours=prices[i],
                variation=0.5,
                ouverture=prices[i],
                plus_haut=prices[i],
                plus_bas=prices[i],
                volume=vol,
                capitalisation=None,
                source="test",
                updated_at=datetime(2026, 1, 1, 16, 0),
            )
        session.commit()

    run = essai_creer(15000.0, 90, socle_monetaire_pct=0.0)
    j = days[-1]
    res = _appliquer_run(run, force=True, now_dt=datetime(j.year, j.month, j.day, 16, 5, tzinfo=timezone.utc))
    assert res is not None and res.regime_live is not None
    by_tk = {c.ticker: c for c in res.regime_live.candidats}
    assert by_tk["BCP"].flash_score is not None and by_tk["ATW"].flash_score is not None
    assert by_tk["BCP"].flash_score > by_tk["ATW"].flash_score
    assert len(res.ordres_pending) == 1
    assert res.ordres_pending[0].side == "buy"
    assert res.ordres_pending[0].ticker == "BCP"


def test_trailing_stop_defensif_6_quand_masi_baisse():
    days = _weekdays(date(2026, 1, 5), 115)
    base = _trending_prices(112)
    _seed_univers(days[:112], masi_trend="up", ticker="ATW", stock_prices=base, volume_mad=1_500_000.0)

    j_sig = days[110]
    j_fill = days[111]
    j_peak = days[112]
    j_def = days[113]

    run = essai_creer(15000.0, 90, socle_monetaire_pct=0.0)
    _appliquer_run(run, force=True, now_dt=datetime(j_sig.year, j_sig.month, j_sig.day, 16, 5, tzinfo=timezone.utc))
    _appliquer_run(essai_actif(), force=False, now_dt=datetime(j_fill.year, j_fill.month, j_fill.day, 16, 5, tzinfo=timezone.utc))

    Session = _session()
    with Session() as session:
        _upsert_index(session, code="MASI", day=j_peak, valeur=18000.0, variation=1.0, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        _upsert_daily(session, ticker="ATW", day=j_peak, cours=200.0, variation=20.0, ouverture=156.0, plus_haut=200.0, plus_bas=156.0, volume=1_500_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        session.commit()
    _appliquer_run(essai_actif(), force=False, now_dt=datetime(j_peak.year, j_peak.month, j_peak.day, 16, 5, tzinfo=timezone.utc))

    # MASI passe sous MM50 (10000 << ~17000) et ATW clôture à 186.0 (-7 % depuis pic 200 -> sous 188, au-dessus de 176)
    with Session() as session:
        _upsert_index(session, code="MASI", day=j_def, valeur=10000.0, variation=-30.0, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        _upsert_daily(session, ticker="ATW", day=j_def, cours=186.0, variation=-7.0, ouverture=196.0, plus_haut=196.0, plus_bas=185.0, volume=1_500_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        session.commit()
    r_def = _appliquer_run(essai_actif(), force=False, now_dt=datetime(j_def.year, j_def.month, j_def.day, 16, 5, tzinfo=timezone.utc))
    assert r_def is not None
    assert r_def.positions[0].stop_price == 188.0
    assert any("Trailing Stop défensif -6 %" in o.raison for o in r_def.ordres_pending)


def test_time_stop_40_seances_libere_capital_mort():
    days = _weekdays(date(2026, 1, 5), 114)
    base = _trending_prices(112)
    _seed_univers(days[:111], masi_trend="up", ticker="ATW", stock_prices=base[:111], volume_mad=1_500_000.0)

    j_sig = days[110]
    j_fill = days[111]
    j_check = days[112]

    run = essai_creer(15000.0, 90, socle_monetaire_pct=0.0)
    _appliquer_run(run, force=True, now_dt=datetime(j_sig.year, j_sig.month, j_sig.day, 16, 5, tzinfo=timezone.utc))

    Session = _session()
    with Session() as session:
        _upsert_index(session, code="MASI", day=j_fill, valeur=18000.0, variation=0.2, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        _upsert_daily(session, ticker="ATW", day=j_fill, cours=132.0, variation=0.0, ouverture=132.0, plus_haut=133.0, plus_bas=131.0, volume=1_500_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        session.commit()
    r_fill = _appliquer_run(essai_actif(), force=False, now_dt=datetime(j_fill.year, j_fill.month, j_fill.day, 16, 5, tzinfo=timezone.utc))
    assert r_fill is not None and len(r_fill.positions) == 1

    with Session() as session:
        session.execute(text("UPDATE essai_positions SET bars_held = 39"))
        _upsert_index(session, code="MASI", day=j_check, valeur=18050.0, variation=0.2, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        _upsert_daily(session, ticker="ATW", day=j_check, cours=132.6, variation=0.45, ouverture=132.2, plus_haut=133.0, plus_bas=132.0, volume=1_500_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        session.commit()

    r_check = _appliquer_run(essai_actif(), force=False, now_dt=datetime(j_check.year, j_check.month, j_check.day, 16, 5, tzinfo=timezone.utc))
    assert r_check is not None
    assert r_check.positions[0].bars_held == 40
    assert any(o.side == "sell" and o.ticker == "ATW" and "Time Stop 40j" in o.raison for o in r_check.ordres_pending)


def test_nav_enregistre_nb_positions_et_motif_scanner_defensif():
    days = _weekdays(date(2026, 1, 5), 112)
    # 1) Régime défensif : nb_positions == 0 et événement attente enrichi du résumé scanner
    _seed_univers(days[:-1], masi_trend="down", ticker="ATW", volume_mad=1_500_000.0)
    j = days[-2]
    run = essai_creer(15000.0, 90, socle_monetaire_pct=0.0)
    r_def = _appliquer_run(run, force=True, now_dt=datetime(j.year, j.month, j.day, 16, 5, tzinfo=timezone.utc))
    assert r_def is not None
    assert len(r_def.nav_historique) == 1
    assert r_def.nav_historique[0].nb_positions == 0
    assert any("valeurs liquides" in ev.raison for ev in r_def.evenements if ev.kind == "attente")

    # 2) Régime haussier + exécution achat T+1 -> nb_positions == 1 sur la barre J+1
    _seed_univers(days[:-1], masi_trend="up", ticker="ATW", volume_mad=1_500_000.0)
    j1 = days[-1]
    run2 = essai_creer(15000.0, 90, socle_monetaire_pct=0.0)
    _appliquer_run(run2, force=True, now_dt=datetime(j.year, j.month, j.day, 16, 5, tzinfo=timezone.utc))
    Session = _session()
    with Session() as session:
        _upsert_index(session, code="MASI", day=j1, valeur=18000.0, variation=0.2, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        _upsert_daily(session, ticker="ATW", day=j1, cours=160.0, variation=0.0, ouverture=160.0, plus_haut=161.0, plus_bas=159.0, volume=1_500_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 6, 1, 16, 0))
        session.commit()
    r_up = _appliquer_run(essai_actif(), force=False, now_dt=datetime(j1.year, j1.month, j1.day, 16, 5, tzinfo=timezone.utc))
    assert r_up is not None
    assert r_up.nav_historique[-1].nb_positions == 1
