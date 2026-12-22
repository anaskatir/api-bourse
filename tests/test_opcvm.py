"""Tests unitaires pour le module OPCVM Maroc (parseur XLSX ASFIM + cache SQLite + API)."""

from __future__ import annotations

import io
import zipfile

from fastapi.testclient import TestClient

from app.db import init_db, opcvm_cache_lire
from app.main import app
from app import opcvm as opcvm_svc


def _build_mini_asfim_xlsx() -> bytes:
    """Construit un mini fichier .xlsx en mémoire fidèle aux colonnes ASFIM A..AB."""
    rows = [
        {"A": "Tableau des performances hebdomadaires au 18-12-2026"},
        {
            "A": "CODE ISIN",
            "B": "Code Maroclear",
            "C": "OPCVM",
            "D": "Société de Gestion",
            "E": "Nature juridique",
            "F": "Classification",
            "H": "Indice Bentchmark",
            "I": "Périodicité VL",
            "J": "Souscripteurs",
            "K": "Affectation des résultats",
            "L": "Commission de souscription",
            "M": "Commission de rachat",
            "N": "Frais de gestion",
            "Q": "AN",
            "R": "VL",
            "S": "YTD",
            "T": "1 jour",
            "U": "1 semaine",
            "V": "1 mois",
            "W": "3 mois",
            "X": "6 mois",
            "Y": "1 an",
            "Z": "2 ans",
            "AA": "3 ans",
            "AB": "5 ans",
        },
        {
            "A": "MA0000030132",
            "B": "3013",
            "C": "BMCI TRESORERIE",
            "D": "CIH CAPITAL MANAGEMENT",
            "E": "SICAV",
            "F": "MONÉTAIRE",
            "H": "TMJ(jj)",
            "I": "QUOTIDIENNE",
            "J": "FGP",
            "K": "CAPITALISANT",
            "L": "0.0125",
            "M": "0.005",
            "N": "0.0195",
            "Q": "150000000.0",
            "R": "124034.6",
            "S": "0.01472",
            "T": "-",
            "U": "0.000253",
            "V": "0.001031",
            "W": "0.003569",
            "X": "0.007299",
            "Y": "0.015057",
            "Z": "0.031164",
            "AA": "0.054151",
            "AB": "0.086317",
        },
        {
            "A": "MA0000030058",
            "B": "3005",
            "C": "FONDS ACTIONS TEST",
            "D": "CDG CAPITAL GESTION",
            "E": "FCP",
            "F": "ACTIONS",
            "H": "MASI",
            "I": "HEBDOMADAIRE",
            "J": "FNPP",
            "K": "CAPITALISANT",
            "L": "0.02",
            "M": "0.0075",
            "N": "0.02",
            "Q": "25000000.0",
            "R": "379.94",
            "S": "-0.128678",
            "T": "-",
            "U": "-0.002023",
            "V": "-0.051786",
            "W": "-",
            "X": "-0.110919",
            "Y": "-0.161095",
            "Z": "0.10051",
            "AA": "0.338807",
            "AB": "0.236019",
        },
    ]

    strings: list[str] = []
    str_idx: dict[str, int] = {}

    def get_si(val: str) -> int:
        if val not in str_idx:
            str_idx[val] = len(strings)
            strings.append(val)
        return str_idx[val]

    sheet_rows_xml = []
    for r_i, row_map in enumerate(rows, start=1):
        cells = []
        for col, val in row_map.items():
            si = get_si(val)
            cells.append(f'<c r="{col}{r_i}" t="s"><v>{si}</v></c>')
        sheet_rows_xml.append(f'<row r="{r_i}">{"".join(cells)}</row>')

    sst_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        + "".join(f"<si><t>{s}</t></si>" for s in strings)
        + "</sst>"
    )
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        + "".join(sheet_rows_xml)
        + "</sheetData></worksheet>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/sharedStrings.xml", sst_xml.encode("utf-8"))
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml.encode("utf-8"))
    return buf.getvalue()


def test_parse_asfim_xlsx_and_categories():
    xlsx = _build_mini_asfim_xlsx()
    res = opcvm_svc.parse_asfim_xlsx(xlsx, "2026-12-18")
    assert res.date_tableau == "2026-12-18"
    assert res.nb_fonds == 2
    assert res.actif_net_total == 175_000_000.0
    assert res.fonds[0].isin == "MA0000030132"  # trié YTD décroissant
    assert res.fonds[0].grand_public is True
    assert res.fonds[0].perf_ytd == 1.47
    assert res.fonds[0].frais_gestion_pct == 1.95
    assert res.fonds[1].isin == "MA0000030058"
    assert res.fonds[1].grand_public is False
    assert res.fonds[1].perf_3m is None  # tiret '-' ignoré
    assert res.fonds[1].perf_ytd == -12.87
    cats = {c.classification: c for c in res.categories}
    assert set(cats.keys()) == {"MONÉTAIRE", "ACTIONS"}
    assert cats["MONÉTAIRE"].meilleur_nom == "BMCI TRESORERIE"


def test_get_opcvm_endpoint_and_sqlite_cache(monkeypatch):
    init_db()
    xlsx = _build_mini_asfim_xlsx()
    parsed = opcvm_svc.parse_asfim_xlsx(xlsx, "2026-12-18")
    opcvm_svc._mem_cache = None
    monkeypatch.setattr(opcvm_svc, "fetch_asfim_opcvm", lambda: parsed)

    with TestClient(app) as client:
        r = client.get("/opcvm?force=true")
        assert r.status_code == 200
        body = r.json()
        assert body["nb_fonds"] == 2
        assert body["date_tableau"] == "2026-12-18"
        assert len(body["societes_gestion"]) == 2

    cached = opcvm_cache_lire()
    assert cached is not None
    assert cached[0] == "2026-12-18"


def test_marche_survivantes_semaine():
    from datetime import date, datetime, timezone
    from sqlalchemy import text
    from app.db import _session, _upsert_daily
    from app.models import Action, SnapshotMarche
    from app.scheduler import market_cache

    init_db()
    d1 = date(2026, 12, 17)
    d2 = date(2026, 12, 22)
    Session = _session()
    with Session() as session:
        session.execute(text("DELETE FROM daily_bars"))
        _upsert_daily(session, ticker="AAA", day=d1, cours=100.0, variation=0.0, ouverture=100.0, plus_haut=100.0, plus_bas=100.0, volume=1_000_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 12, 17, 16, 0))
        _upsert_daily(session, ticker="BBB", day=d1, cours=100.0, variation=0.0, ouverture=100.0, plus_haut=100.0, plus_bas=100.0, volume=1_000_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 12, 17, 16, 0))
        _upsert_daily(session, ticker="CCC", day=d1, cours=100.0, variation=0.0, ouverture=100.0, plus_haut=100.0, plus_bas=100.0, volume=1_000_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 12, 17, 16, 0))
        _upsert_daily(session, ticker="AAA", day=d2, cours=106.0, variation=1.5, ouverture=105.0, plus_haut=106.0, plus_bas=105.0, volume=1_000_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 12, 22, 16, 0))
        _upsert_daily(session, ticker="BBB", day=d2, cours=102.0, variation=-0.5, ouverture=103.0, plus_haut=103.0, plus_bas=102.0, volume=1_000_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 12, 22, 16, 0))
        _upsert_daily(session, ticker="CCC", day=d2, cours=95.0, variation=-2.0, ouverture=97.0, plus_haut=97.0, plus_bas=95.0, volume=1_000_000.0, capitalisation=None, source="test", updated_at=datetime(2026, 12, 22, 16, 0))
        session.commit()

    market_cache.set(
        SnapshotMarche(
            scraped_at=datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc),
            source="test",
            actions=[
                Action(ticker="AAA", nom="Alpha", dernier_cours=106.0, variation_pct=1.5, volume=1_000_000.0, source="test"),
                Action(ticker="BBB", nom="Beta", dernier_cours=102.0, variation_pct=-0.5, volume=1_000_000.0, source="test"),
                Action(ticker="CCC", nom="Gamma", dernier_cours=95.0, variation_pct=-2.0, volume=1_000_000.0, source="test"),
            ],
        )
    )
    try:
        with TestClient(app) as client:
            r = client.get("/marche/survivantes")
            assert r.status_code == 200
            body = r.json()
            assert body["nb_seances"] == 2
            assert body["nb_survivantes"] == 2
            assert [s["ticker"] for s in body["survivantes"]] == ["AAA", "BBB"]
            assert body["survivantes"][0]["perf_semaine_pct"] == 6.0
            assert body["survivantes"][1]["perf_semaine_pct"] == 2.0
            assert body["survivantes"][1]["variation_jour_pct"] == -0.5
    finally:
        market_cache.clear()
        with Session() as session:
            session.execute(text("DELETE FROM daily_bars"))
            session.commit()


def test_marche_survivantes_semaine_sans_repli_journalier(monkeypatch):
    from datetime import date, datetime, timezone
    from app import main as main_mod
    from app.models import Action, PointHistorique, SnapshotMarche

    snap = SnapshotMarche(
        scraped_at=datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc),
        source="test",
        actions=[
            Action(ticker="IAM", nom="Maroc Telecom", dernier_cours=91.01, variation_pct=4.01, volume=1_000_000.0, source="test"),
        ],
    )
    monkeypatch.setattr(main_mod, "_snapshot", lambda: snap)
    monkeypatch.setattr(
        main_mod,
        "all_history_window",
        lambda _start, _end: {
            "IAM": [
                PointHistorique(
                    ticker="IAM",
                    date=date(2026, 12, 22),
                    cours_cloture=91.01,
                    cours_courant=91.01,
                    variation=4.01,
                    source="test",
                )
            ]
        },
    )

    with TestClient(app) as client:
        r = client.get("/marche/survivantes")
        assert r.status_code == 200
        body = r.json()
        assert body["nb_seances"] == 1
        assert body["nb_survivantes"] == 0
        assert body["survivantes"] == []
