"""Collecteur et parseur natif des tableaux hebdomadaires OPCVM officiels ASFIM."""

from __future__ import annotations

import io
import logging
import time
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import httpx

from app.db import opcvm_cache_ecrire, opcvm_cache_lire
from app.models import OpcvmCategorieResume, OpcvmItem, OpcvmResponse

logger = logging.getLogger(__name__)

ASFIM_PROXY_URL = "https://asfim.ma/api/fundshare.php"
CACHE_MAX_AGE = timedelta(hours=24)

_ORDRE_CATEGORIES = [
    "MONÉTAIRE",
    "OCT",
    "OMLT",
    "DIVERSIFIÉ",
    "ACTIONS",
    "CONTRACTUEL",
]

_mem_cache: tuple[datetime, OpcvmResponse] | None = None


def _col_letters(cell_ref: str) -> str:
    return "".join(ch for ch in cell_ref if ch.isalpha()).upper()


def _parse_xlsx_rows(content: bytes) -> list[dict[str, str]]:
    """Lit la première feuille d'un .xlsx via la bibliothèque standard (zipfile + ElementTree)."""
    ns = {"a": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        sst: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root_s = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root_s.findall("a:si", ns):
                sst.append("".join(t.text or "" for t in si.findall(".//a:t", ns)))

        sheet_names = sorted(n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
        if not sheet_names:
            raise ValueError("Aucune feuille trouvée dans le fichier XLSX ASFIM")

        root = ET.fromstring(zf.read(sheet_names[0]))
        rows_out: list[dict[str, str]] = []
        for row in root.findall(".//a:sheetData/a:row", ns):
            vals: dict[str, str] = {}
            for c in row.findall("a:c", ns):
                col = _col_letters(c.attrib.get("r", ""))
                if not col:
                    continue
                t = c.attrib.get("t")
                v = c.find("a:v", ns)
                if v is None or v.text is None:
                    is_el = c.find("a:is", ns)
                    val = "".join(x.text or "" for x in is_el.findall(".//a:t", ns)) if is_el is not None else ""
                elif t == "s":
                    idx = int(v.text)
                    val = sst[idx] if 0 <= idx < len(sst) else ""
                else:
                    val = v.text
                vals[col] = val.strip()
            if vals:
                rows_out.append(vals)
        return rows_out


def _to_float(val: str | None) -> float | None:
    if val is None:
        return None
    txt = val.strip().replace(",", ".")
    if not txt or txt in {"-", "—", "n/d", "N/A"}:
        return None
    try:
        num = float(txt)
    except ValueError:
        return None
    return num if num == num else None


def _to_pct(val: str | None) -> float | None:
    num = _to_float(val)
    if num is None:
        return None
    return round(num * 100.0, 2)


def _normaliser_categorie(raw: str | None) -> str:
    txt = (raw or "").strip().upper()
    if not txt:
        return "AUTRE"
    if "MONET" in txt or "MONÉT" in txt:
        return "MONÉTAIRE"
    if "DIVERS" in txt:
        return "DIVERSIFIÉ"
    if "ACTION" in txt:
        return "ACTIONS"
    if "CONTRACT" in txt:
        return "CONTRACTUEL"
    if txt in {"OCT", "OMLT"}:
        return txt
    return txt


def _clean_str(val: str | None) -> str | None:
    if val is None:
        return None
    txt = val.strip()
    if not txt or txt == "-":
        return None
    return txt


def parse_asfim_xlsx(content: bytes, date_tableau: str) -> OpcvmResponse:
    """Convertit un export XLSX hebdomadaire ASFIM en OpcvmResponse structuré."""
    rows = _parse_xlsx_rows(content)
    if len(rows) < 3:
        raise ValueError("Fichier ASFIM vide ou incomplet")

    titre = rows[0].get("A") or f"Tableau des performances hebdomadaires au {date_tableau}"
    fonds: list[OpcvmItem] = []
    societes_set: set[str] = set()
    par_cat: dict[str, list[OpcvmItem]] = defaultdict(list)

    for row in rows[2:]:
        isin = _clean_str(row.get("A"))
        nom = _clean_str(row.get("C"))
        if not isin or not nom:
            continue
        sdg = _clean_str(row.get("D")) or "Non renseignée"
        cat = _normaliser_categorie(row.get("F"))
        souscr = _clean_str(row.get("J"))
        an = _to_float(row.get("Q"))
        vl = _to_float(row.get("R"))

        item = OpcvmItem(
            isin=isin,
            code_maroclear=_clean_str(row.get("B")),
            nom=nom,
            societe_gestion=sdg,
            nature=_clean_str(row.get("E")),
            classification=cat,
            benchmark=_clean_str(row.get("H")),
            periodicite=_clean_str(row.get("I")),
            souscripteurs=souscr,
            affectation=_clean_str(row.get("K")),
            grand_public=bool(souscr and "FGP" in souscr.upper()),
            frais_souscription_pct=_to_pct(row.get("L")),
            frais_rachat_pct=_to_pct(row.get("M")),
            frais_gestion_pct=_to_pct(row.get("N")),
            actif_net=round(an, 2) if an is not None else None,
            vl=round(vl, 2) if vl is not None else None,
            perf_ytd=_to_pct(row.get("S")),
            perf_1s=_to_pct(row.get("U")),
            perf_1m=_to_pct(row.get("V")),
            perf_3m=_to_pct(row.get("W")),
            perf_6m=_to_pct(row.get("X")),
            perf_1a=_to_pct(row.get("Y")),
            perf_2a=_to_pct(row.get("Z")),
            perf_3a=_to_pct(row.get("AA")),
            perf_5a=_to_pct(row.get("AB")),
        )
        fonds.append(item)
        societes_set.add(sdg)
        par_cat[cat].append(item)

    if not fonds:
        raise ValueError("Aucun OPCVM valide extrait du fichier ASFIM")

    fonds.sort(key=lambda f: (f.perf_ytd is not None, f.perf_ytd if f.perf_ytd is not None else -9999.0), reverse=True)

    categories: list[OpcvmCategorieResume] = []
    toutes_cats = sorted(
        par_cat.keys(),
        key=lambda c: (_ORDRE_CATEGORIES.index(c) if c in _ORDRE_CATEGORIES else 99, c),
    )
    for cat in toutes_cats:
        items = par_cat[cat]
        an_cat = sum(i.actif_net for i in items if i.actif_net is not None)
        ytds = [i.perf_ytd for i in items if i.perf_ytd is not None]
        p1as = [i.perf_1a for i in items if i.perf_1a is not None]
        best = max(
            (i for i in items if i.perf_ytd is not None),
            key=lambda i: i.perf_ytd or -9999.0,
            default=None,
        )
        categories.append(
            OpcvmCategorieResume(
                classification=cat,
                nb_fonds=len(items),
                actif_net_total=round(an_cat, 2),
                ytd_moyen=round(sum(ytds) / len(ytds), 2) if ytds else None,
                perf_1a_moyenne=round(sum(p1as) / len(p1as), 2) if p1as else None,
                meilleur_nom=best.nom if best else None,
                meilleur_ytd=best.perf_ytd if best else None,
            )
        )

    an_total = round(sum(f.actif_net for f in fonds if f.actif_net is not None), 2)
    return OpcvmResponse(
        date_tableau=date_tableau,
        titre=titre,
        source="ASFIM",
        updated_at=datetime.now(timezone.utc).isoformat(),
        nb_fonds=len(fonds),
        actif_net_total=an_total,
        categories=categories,
        societes_gestion=sorted(societes_set),
        fonds=fonds,
    )


def _http_get_retry(client: httpx.Client, params: dict[str, str], attempts: int = 3) -> httpx.Response:
    last_exc: Exception | None = None
    for i in range(attempts):
        try:
            resp = client.get(ASFIM_PROXY_URL, params=params)
            resp.raise_for_status()
            return resp
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if i + 1 < attempts:
                time.sleep(1.5 * (i + 1))
    assert last_exc is not None
    raise last_exc


def fetch_asfim_opcvm() -> OpcvmResponse:
    """Télécharge le dernier tableau hebdomadaire officiel depuis asfim.ma."""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; CasaBourseTerminal/1.2)"}
    with httpx.Client(timeout=25.0, follow_redirects=True, headers=headers) as client:
        r_list = _http_get_retry(client, {"endpoint": "counter", "page": "1", "is_hebdo": "true"})
        data = r_list.json()
        results = data.get("results") or []
        if not results or not results[0].get("date"):
            raise ValueError("Liste ASFIM vide ou sans date")
        dt = str(results[0]["date"])
        r_xlsx = _http_get_retry(client, {"endpoint": "performances/export", "date": dt})
        return parse_asfim_xlsx(r_xlsx.content, dt)


def obtenir_opcvm(*, force_refresh: bool = False) -> OpcvmResponse:
    """Renvoie les performances OPCVM depuis le cache mémoire/SQLite (TTL 24h) ou ASFIM."""
    global _mem_cache
    now_utc = datetime.now(timezone.utc)

    if not force_refresh and _mem_cache is not None:
        cached_at, cached_resp = _mem_cache
        if now_utc - cached_at < CACHE_MAX_AGE:
            return cached_resp

    cached_db = opcvm_cache_lire()
    if not force_refresh and cached_db is not None:
        _, updated_at, payload_json = cached_db
        updated_cmp = updated_at.replace(tzinfo=timezone.utc) if updated_at.tzinfo is None else updated_at
        if now_utc - updated_cmp < CACHE_MAX_AGE:
            resp = OpcvmResponse.model_validate_json(payload_json)
            _mem_cache = (updated_cmp, resp)
            return resp

    try:
        fresh = fetch_asfim_opcvm()
        opcvm_cache_ecrire(fresh.date_tableau, fresh.model_dump_json())
        _mem_cache = (now_utc, fresh)
        logger.info("OPCVM ASFIM mis à jour: %s fonds (%s)", fresh.nb_fonds, fresh.date_tableau)
        return fresh
    except Exception as exc:  # noqa: BLE001
        logger.warning("Échec récupération ASFIM (%s) — repli cache SQLite", exc)
        if cached_db is not None:
            _, updated_at, payload_json = cached_db
            updated_cmp = updated_at.replace(tzinfo=timezone.utc) if updated_at.tzinfo is None else updated_at
            resp = OpcvmResponse.model_validate_json(payload_json)
            _mem_cache = (updated_cmp, resp)
            return resp
        raise
