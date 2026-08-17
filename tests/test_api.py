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
