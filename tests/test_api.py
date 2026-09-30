import os
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

os.environ["CASA_BOURSE_SKIP_SCHEDULER"] = "1"

from app.db import persist_snapshot
from app.main import app
from app.models import Action, Indice, SnapshotMarche
from app.scheduler import market_cache


@pytest.fixture
def client():
    snap = SnapshotMarche(
        scraped_at=datetime(2026, 8, 17, 12, 0, tzinfo=timezone.utc),
        source="test",
        actions=[
            Action(
                ticker="IAM",
                nom="Maroc Telecom",
                dernier_cours=98.6,
                variation_pct=0.15,
                volume=1_000_000,
                capitalisation=90_000_000_000,
                source="test",
            )
        ],
        masi=Indice(code="MASI", nom="MASI", valeur=18773.53, variation_pct=-0.24, source="test"),
        madex=Indice(code="MADEX", nom="MADEX", valeur=15234.1, variation_pct=-0.10, source="test"),
    )
    market_cache.set(snap)
    with TestClient(app) as test_client:
        persist_snapshot(snap)
        yield test_client


def test_health(client: TestClient):
    res = client.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body["actions_count"] == 1
    assert body["delay_minutes"] == 15
    assert body["historique"]["n_seances"] >= 1
    assert body["historique"]["n_tickers"] >= 1


def test_actions_and_ticker(client: TestClient):
    res = client.get("/actions")
    assert res.status_code == 200
    assert res.json()[0]["ticker"] == "IAM"
    detail = client.get("/actions/iam")
    assert detail.status_code == 200
    assert isinstance(detail.json()["dernier_cours"], float)


def test_masi(client: TestClient):
    res = client.get("/indices/masi")
    assert res.status_code == 200
    assert res.json()["valeur"] == 18773.53


def test_madex(client: TestClient):
    res = client.get("/indices/madex")
    assert res.status_code == 200
    assert res.json()["code"] == "MADEX"


def test_unknown_ticker(client: TestClient):
    assert client.get("/actions/XXXX").status_code == 404


def test_historique_daily(client: TestClient):
    res = client.get("/actions/IAM/historique")
    assert res.status_code == 200
    rows = res.json()
    assert len(rows) == 1
    point = rows[0]
    assert point["ticker"] == "IAM"
    assert point["date"] == "2026-08-17"
    assert point["cours_cloture"] == 98.6
    assert point["cours_courant"] == 98.6
    assert point["variation"] == 0.15
    assert point["volume"] == 1_000_000


def test_indice_historique(client: TestClient):
    res = client.get("/indices/MASI/historique")
    assert res.status_code == 200
    assert res.json()[0]["code"] == "MASI"
    assert res.json()[0]["valeur"] == 18773.53


def test_actions_replient_sur_sqlite_si_scrape_echoue(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    from app.db import snapshot_depuis_base
    from app.scheduler import market_cache
    from app.scraper import ScraperError

    repli = snapshot_depuis_base()
    assert repli is not None
    assert any(action.ticker == "IAM" for action in repli.actions)

    monkeypatch.setattr(
        "app.scheduler.fetch_snapshot",
        lambda: (_ for _ in ()).throw(ScraperError("réseau coupé")),
    )
    market_cache.clear()

    res = client.get("/actions")
    assert res.status_code == 200
    assert any(action["ticker"] == "IAM" for action in res.json())


def test_indicateurs_insufficient_history(client: TestClient):
    res = client.get("/actions/IAM/indicateurs")
    assert res.status_code == 200
    body = res.json()
    assert body["n_seances"] == 1
    assert body["mm20"] is None
    assert body["mm50"] is None
    assert "historique insuffisant" in (body["message"] or "")
    assert "MM50" in (body["message"] or "")


def test_analyse_is_factual_only(client: TestClient):
    res = client.get("/actions/IAM/analyse")
    assert res.status_code == 200
    body = res.json()
    assert set(body) >= {
        "ticker",
        "cours_actuel",
        "tendance",
        "rsi",
        "rsi_zone",
        "volume_relatif",
        "backtest_disponible",
    }
    assert "recommandation" not in body
    assert "action" not in body
    assert body["tendance"] is None
    assert body["backtest_disponible"] is False


def test_backtest_insufficient_history(client: TestClient):
    res = client.get("/backtest/IAM", params={"strategie": "mm_cross"})
    assert res.status_code == 200
    body = res.json()
    assert body["disponible"] is False
    assert "historique insuffisant" in (body["message"] or "")
    assert "conseil d'investissement" in body["avertissement"]


def test_backtest_ibs_counts_ohlc_bars(client: TestClient):
    res = client.get("/backtest/IAM", params={"strategie": "ibs"})
    assert res.status_code == 200
    body = res.json()
    assert body["strategie"] == "ibs"
    assert body["disponible"] is False
    assert "OHLC" in (body["message"] or "")
    assert "plus_haut" in (body["message"] or "")
    # n_seances = barres OHLC valides seulement (pas les 140 closes sans High/Low)
    assert body["n_seances"] < 5
    assert body["frais_par_transaction_pct"] == 0.45


def test_backtest_rsi2_uses_close_only_history(client: TestClient):
    """RSI2 doit compter les barres Close même sans High/Low (contrairement à IBS)."""
    from datetime import date, timedelta

    from app.db import _session, _upsert_daily

    Session = _session()
    start = date(2026, 6, 1)
    prices = [100.0]
    for i in range(1, 20):
        falling = ((i - 1) // 4) % 2 == 0
        prices.append(prices[-1] * (0.90 if falling else 1.12))
    with Session() as session:
        for i, px in enumerate(prices):
            _upsert_daily(
                session,
                ticker="IAM",
                day=start + timedelta(days=i),
                cours=px,
                variation=0.0,
                volume=None,
                capitalisation=None,
                source="test-rsi2",
                updated_at=datetime(2026, 6, 1, 12, 0),
                ouverture=None,
                plus_haut=None,
                plus_bas=None,
            )
        session.commit()

    res = client.get("/backtest/IAM", params={"strategie": "rsi2", "frais_pct": 0.45})
    assert res.status_code == 200
    body = res.json()
    assert body["strategie"] == "rsi2"
    assert body["disponible"] is True
    assert body["n_seances"] >= 15
    assert body["n_entrees"] is not None and body["n_entrees"] >= 1
    assert body["frais_par_transaction_pct"] == 0.45
    assert body["performance_strategie_pct"] is not None


def test_backtest_scan_rsi2_sorted_and_cached(client: TestClient):
    from datetime import date, timedelta

    from app.backtest import clear_scan_cache
    from app.db import _session, _upsert_daily

    clear_scan_cache()
    Session = _session()

    def seed(ticker: str, start: date, n: int = 20) -> None:
        prices = [100.0]
        for i in range(1, n):
            falling = ((i - 1) // 4) % 2 == 0
            prices.append(prices[-1] * (0.90 if falling else 1.12))
        with Session() as session:
            for i, px in enumerate(prices):
                _upsert_daily(
                    session,
                    ticker=ticker,
                    day=start + timedelta(days=i),
                    cours=px,
                    variation=0.0,
                    volume=None,
                    capitalisation=None,
                    source="test-scan",
                    updated_at=datetime(2026, 6, 1, 12, 0),
                    ouverture=None,
                    plus_haut=None,
                    plus_bas=None,
                )
            session.commit()

    seed("AAA", date(2026, 5, 1))
    seed("ZZZ", date(2026, 5, 1))

    res = client.get("/backtest/scan", params={"strategie": "rsi2"})
    assert res.status_code == 200
    body = res.json()
    assert "hasard statistique" in body["avertissement_global"]
    assert body["depuis_cache"] is False
    assert body["n_tickers"] >= 2
    dispo = [r for r in body["resultats"] if r["disponible"]]
    assert len(dispo) >= 2
    perfs = [r["performance_strategie_pct"] for r in dispo]
    assert perfs == sorted(perfs, reverse=True)
    # Indisponibles après les disponibles
    saw_indispo = False
    for r in body["resultats"]:
        if not r["disponible"]:
            saw_indispo = True
        elif saw_indispo:
            assert False, "disponible après indisponible"

    res2 = client.get("/backtest/scan", params={"strategie": "rsi2"})
    assert res2.json()["depuis_cache"] is True
