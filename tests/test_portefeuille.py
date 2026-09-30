"""Portefeuille simulé : CRUD, P&L, comparaison factuelle au MASI."""

from datetime import date, datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.db import delete_position, list_positions, persist_snapshot
from app.main import app
from app.models import Action, Indice, SnapshotMarche, PointIndice
from app.portefeuille import SEUIL_SEANCES_SIGNIFICATIF, _point_masi_debut
from app.scheduler import market_cache


def _snapshot(
    *,
    iam: float = 98.6,
    masi: float = 18773.53,
    scraped_at: datetime | None = None,
) -> SnapshotMarche:
    return SnapshotMarche(
        scraped_at=scraped_at or datetime(2026, 8, 17, 12, 0, tzinfo=timezone.utc),
        source="test",
        actions=[
            Action(
                ticker="IAM",
                nom="Maroc Telecom",
                dernier_cours=iam,
                variation_pct=0.15,
                volume=1_000_000,
                capitalisation=90_000_000_000,
                source="test",
            )
        ],
        masi=Indice(code="MASI", nom="MASI", valeur=masi, variation_pct=-0.24, source="test"),
        madex=Indice(code="MADEX", nom="MADEX", valeur=15234.1, variation_pct=-0.10, source="test"),
    )


def _vider() -> None:
    for row in list_positions():
        delete_position(row.id)


def _achat(
    client: TestClient,
    *,
    ticker: str = "IAM",
    quantite: float = 10,
    prix_achat: float = 98.6,
    date_achat: str = "2026-08-17",
    notes: str | None = None,
):
    payload = {
        "ticker": ticker,
        "quantite": quantite,
        "prix_achat": prix_achat,
        "date_achat": date_achat,
    }
    if notes is not None:
        payload["notes"] = notes
    return client.post("/portefeuille/positions", json=payload)


def test_point_masi_debut_couverture():
    points = [
        PointIndice(code="MASI", date=date(2026, 8, 17), valeur=100.0, variation=0.0, source="t"),
        PointIndice(code="MASI", date=date(2026, 8, 18), valeur=110.0, variation=10.0, source="t"),
    ]
    exact, complet = _point_masi_debut(points, date(2026, 8, 17))
    assert complet is True
    assert exact is not None and exact.valeur == 100.0

    avant, complet_avant = _point_masi_debut(points, date(2026, 8, 20))
    assert complet_avant is True
    assert avant is not None and avant.valeur == 110.0

    tardif, incomplet = _point_masi_debut(points, date(2026, 1, 5))
    assert incomplet is False
    assert tardif is not None and tardif.date == date(2026, 8, 17)

    vide, _ = _point_masi_debut([], date(2026, 8, 17))
    assert vide is None


def test_crud_position_et_solder():
    snap = _snapshot()
    market_cache.set(snap)
    with TestClient(app) as client:
        persist_snapshot(snap)
        _vider()

        vide = client.get("/portefeuille/positions")
        assert vide.status_code == 200
        assert vide.json() == []

        created = _achat(client, notes="lot de test")
        assert created.status_code == 201
        body = created.json()
        assert body["ticker"] == "IAM"
        assert body["statut"] == "ouverte"
        assert body["cours_actuel"] == 98.6
        assert body["cout"] == 986.0
        assert body["pnl_mad"] == 0.0
        assert body["notes"] == "lot de test"
        position_id = body["id"]

        listed = client.get("/portefeuille/positions")
        assert listed.status_code == 200
        assert len(listed.json()) == 1

        solded = client.patch(
            f"/portefeuille/positions/{position_id}",
            json={"date_vente": "2026-08-17"},
        )
        assert solded.status_code == 200
        solde = solded.json()
        assert solde["statut"] == "soldee"
        assert solde["prix_vente"] == 98.6
        assert solde["date_vente"] == "2026-08-17"

        deleted = client.delete(f"/portefeuille/positions/{position_id}")
        assert deleted.status_code == 204
        assert client.get("/portefeuille/positions").json() == []
        _vider()


def test_rejets_validation():
    snap = _snapshot()
    market_cache.set(snap)
    with TestClient(app) as client:
        persist_snapshot(snap)
        _vider()

        assert _achat(client, ticker="XXXX").status_code == 404
        assert _achat(client, quantite=0).status_code == 422
        assert _achat(client, prix_achat=-1).status_code == 422
        futur = (date.today() + timedelta(days=30)).isoformat()
        assert _achat(client, date_achat=futur).status_code == 400

        created = _achat(client)
        position_id = created.json()["id"]
        trop_tot = client.patch(
            f"/portefeuille/positions/{position_id}",
            json={"date_vente": "2026-08-10", "prix_vente": 90},
        )
        assert trop_tot.status_code == 400

        assert client.delete("/portefeuille/positions/999999").status_code == 404
        _vider()


def test_performance_vs_masi_factuelle():
    base = _snapshot(iam=98.6, masi=18773.53)
    live = _snapshot(iam=108.46, masi=19712.2065)
    market_cache.set(live)
    with TestClient(app) as client:
        persist_snapshot(base)
        _vider()
        created = _achat(client, quantite=10, prix_achat=98.6, date_achat="2026-08-17")
        assert created.status_code == 201

        res = client.get("/portefeuille/performance")
        assert res.status_code == 200
        body = res.json()
        assert body["n_ouvertes"] == 1
        assert body["n_soldees"] == 0
        assert body["valeur_actuelle"] == 1084.6
        assert body["pnl_mad"] == 98.6
        assert body["pnl_pct"] == 10.0
        assert body["performance_portefeuille_pct"] == 10.0
        assert body["performance_masi_pct"] == 5.0
        assert body["ecart_pct"] == 5.0
        assert body["comparaison_disponible"] is True
        assert body["comparaison_significative"] is False
        assert "Performance du portefeuille" in body["message"]
        assert "Celle du MASI" in body["message"]
        assert "Écart" in body["message"]
        assert "tendance" in body["message"]
        assert "bats le marché" not in body["message"].lower()
        assert "bonne stratégie" not in body["message"].lower()
        assert "recommandation" not in body
        assert "conseil en investissement" in body["avertissement"]
        _vider()


def test_performance_historique_masi_insuffisant():
    snap = _snapshot()
    market_cache.set(snap)
    with TestClient(app) as client:
        persist_snapshot(snap)
        _vider()
        created = _achat(client, date_achat="2026-01-05", prix_achat=90.0)
        assert created.status_code == 201

        res = client.get("/portefeuille/performance")
        assert res.status_code == 200
        body = res.json()
        assert body["comparaison_disponible"] is True
        assert body["comparaison_significative"] is False
        assert body["masi_date_debut"] == "2026-08-17"
        assert body["periode_debut"] == "2026-01-05"
        assert "ne couvre pas toute la période" in body["message"]
        _vider()


def test_performance_sans_historique_masi():
    snap = _snapshot()
    snap.masi = None
    market_cache.set(snap)
    with TestClient(app) as client:
        persist_snapshot(snap)
        from sqlalchemy import delete as sql_delete

        from app.db import IndexHistory, _session

        SessionLocal = _session()
        with SessionLocal() as session:
            session.execute(sql_delete(IndexHistory))
            session.commit()

        try:
            _vider()
            created = _achat(client)
            assert created.status_code == 201
            res = client.get("/portefeuille/performance")
            assert res.status_code == 200
            body = res.json()
            assert body["comparaison_disponible"] is False
            assert body["performance_masi_pct"] is None
            assert "Historique MASI insuffisant" in body["message"]
            assert body["pnl_pct"] == 0.0
        finally:
            persist_snapshot(_snapshot())
            _vider()


def test_performance_vide():
    snap = _snapshot()
    market_cache.set(snap)
    with TestClient(app) as client:
        persist_snapshot(snap)
        _vider()
        res = client.get("/portefeuille/performance")
        assert res.status_code == 200
        body = res.json()
        assert body["n_ouvertes"] == 0
        assert body["comparaison_disponible"] is False
        assert body["message"] == "Aucune position simulée."
        assert "conseil en investissement" in body["avertissement"]


def test_pnl_position_soldee():
    snap = _snapshot(iam=98.6)
    market_cache.set(snap)
    with TestClient(app) as client:
        persist_snapshot(snap)
        _vider()
        created = _achat(client, quantite=10, prix_achat=100.0)
        position_id = created.json()["id"]
        client.patch(
            f"/portefeuille/positions/{position_id}",
            json={"date_vente": "2026-08-17", "prix_vente": 90.0},
        )
        res = client.get("/portefeuille/performance")
        body = res.json()
        assert body["n_ouvertes"] == 0
        assert body["n_soldees"] == 1
        assert body["valeur_actuelle"] == 0.0
        assert body["pnl_mad"] == -100.0
        assert body["pnl_pct"] == -10.0
        _vider()


def test_seuil_significatif_documente():
    assert SEUIL_SEANCES_SIGNIFICATIF == 20
