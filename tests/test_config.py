import os

import pytest
from fastapi.testclient import TestClient

os.environ["CASA_BOURSE_SKIP_SCHEDULER"] = "1"


def test_production_hides_docs(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    # Recharger config + app pour prendre en compte ENVIRONMENT
    import importlib

    import app.config
    import app.main

    importlib.reload(app.config)
    importlib.reload(app.main)

    with TestClient(app.main.app) as client:
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/", follow_redirects=False).status_code == 307
        assert client.get("/", follow_redirects=False).headers["location"] == "/health"


def test_madex_503_on_wafabourse_fallback(monkeypatch: pytest.MonkeyPatch):
    from datetime import datetime, timezone

    from app.models import Action, Indice, SnapshotMarche
    from app.scheduler import market_cache

    import importlib
    import app.main

    importlib.reload(app.main)

    snap = SnapshotMarche(
        scraped_at=datetime.now(timezone.utc),
        source="wafabourse (fallback BVC)",
        actions=[
            Action(
                ticker="IAM",
                nom="Maroc Telecom",
                dernier_cours=98.6,
                variation_pct=0.15,
                source="wafabourse",
            )
        ],
        masi=Indice(code="MASI", nom="MASI", valeur=18773.53, variation_pct=-0.24, source="wafabourse"),
        madex=None,
    )
    market_cache.set(snap)

    with TestClient(app.main.app) as client:
        res = client.get("/indices/madex")
        assert res.status_code == 503
        assert "WafaBourse" in res.json()["detail"]
