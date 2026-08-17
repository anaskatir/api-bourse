from datetime import datetime, timezone

from app.models import Action, Indice, SnapshotMarche
from app.scraper import parse_bvc_index_watch, parse_bvc_indices, parse_bvc_listing_payload


def test_parse_bvc_listing_returns_typed_actions():
    import json
    from pathlib import Path

    payload = json.loads((Path(__file__).parent / "fixtures" / "bvc_listing.json").read_text(encoding="utf-8"))
    actions = parse_bvc_listing_payload(payload)
    assert actions
    iam = actions[0]
    assert isinstance(iam, Action)
    assert iam.ticker == "IAM"
    assert isinstance(iam.dernier_cours, float)
    assert iam.dernier_cours == 101.2
    assert isinstance(iam.variation_pct, float)
    assert iam.variation_pct == 1.2
    assert iam.capitalisation == 80_000_000_000
    assert iam.source == "bvc"


def test_parse_bvc_listing_rejects_unknown_structure():
    import pytest
    from app.scraper import ScraperError

    with pytest.raises(ScraperError, match="structure"):
        parse_bvc_listing_payload({"pageProps": {"node": {"field_vactory_paragraphs": []}}})


def test_parse_masi_from_index_watch():
    payload = {
        "data": [
            {
                "title": "Indices",
                "items": [
                    {
                        "index": "MASI",
                        "index_url": "/fr/live-market/indices/MASI",
                        "field_index_value": 18773.53,
                        "field_var_veille": -0.24,
                        "veille": 18819.07,
                    }
                ],
            }
        ]
    }
    masi = parse_bvc_index_watch(payload)
    assert masi is not None
    assert isinstance(masi, Indice)
    assert masi.code == "MASI"
    assert isinstance(masi.valeur, float)
    assert masi.valeur == 18773.53


def test_parse_madex_from_index_watch():
    payload = {
        "data": [
            {
                "title": "Indices",
                "items": [
                    {
                        "index": "MASI",
                        "index_url": "/fr/live-market/indices/MASI",
                        "field_index_value": 18773.53,
                        "field_var_veille": -0.24,
                    },
                    {
                        "index": "MADEX",
                        "index_url": "/fr/live-market/indices/MADEX",
                        "field_index_value": 15234.1,
                        "field_var_veille": -0.10,
                    },
                ],
            }
        ]
    }
    codes = {idx.code: idx.valeur for idx in parse_bvc_indices(payload)}
    assert codes["MASI"] == 18773.53
    assert codes["MADEX"] == 15234.1


def test_snapshot_model():
    snap = SnapshotMarche(
        scraped_at=datetime.now(timezone.utc),
        source="test",
        actions=[
            Action(ticker="T2S", nom="T2S Group Holding", dernier_cours=246.0, variation_pct=3.36, source="test")
        ],
    )
    assert snap.actions[0].dernier_cours > 0
