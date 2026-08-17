"""Scraping de la cote BVC.

La page publique
https://www.casablanca-bourse.com/fr/live-market/marche-actions-listing
est une application Next.js. Les cours ne sont pas dans le HTML statique :
ils arrivent via
  GET /_next/data/{buildId}/fr/live-market/marche-actions-listing.json
et via le proxy Drupal
  GET /api/proxy/fr/api/bourse_data/market_watch
  GET /api/proxy/fr/api/bourse/dashboard/grouped_index_watch

Le site pose un WAF F5/TSPD. Si ces JSON sont inaccessibles, on bascule
sur le flux public WafaBourse (même cote CSE, différé 15 min).
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

from app.models import Action, Indice, SnapshotMarche

logger = logging.getLogger(__name__)

BVC_ORIGIN = "https://www.casablanca-bourse.com"
WAFA_ORIGIN = "https://www.wafabourse.com"
LISTING_PATH = "/fr/live-market/marche-actions-listing"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/json, application/vnd.api+json, text/html;q=0.8",
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
}


class ScraperError(RuntimeError):
    """Le site source est indisponible ou la structure a changé."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _num(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace("\u00a0", " ").replace(" ", "").replace(",", ".")
    text = re.sub(r"[^0-9.+-]", "", text)
    if not text or text in {".", "+", "-"}:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _client(verify: bool = True) -> httpx.Client:
    return httpx.Client(
        headers=HEADERS,
        timeout=httpx.Timeout(30.0),
        follow_redirects=True,
        verify=verify,
    )


def parse_bvc_listing_payload(payload: dict[str, Any]) -> list[Action]:
    """Parse le JSON Next.js de marche-actions-listing (widget marches-actions)."""
    try:
        paragraphs = payload["pageProps"]["node"]["field_vactory_paragraphs"]
    except (KeyError, TypeError) as exc:
        raise ScraperError("JSON BVC inattendu : pageProps.node.field_vactory_paragraphs manquant") from exc

    for block in paragraphs:
        component = (block or {}).get("field_vactory_component") or {}
        if component.get("widget_id") != "bourse_data_listing:marches-actions":
            continue
        raw = component.get("widget_data")
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        extra = (parsed or {}).get("extra_field", {}).get("collection", {}).get("data", {})
        instruments_data = extra.get("data") or []
        labels = {inst.get("uuid"): inst.get("label") for inst in (parsed or {}).get("instruments") or []}
        actions: list[Action] = []
        for item in instruments_data:
            attr = item.get("attributes") or {}
            rel = ((item.get("relationships") or {}).get("symbol") or {}).get("data") or {}
            uuid = rel.get("id")
            nom = labels.get(uuid) or attr.get("libelleFR") or attr.get("libelle") or ""
            ticker = (
                attr.get("ticker")
                or attr.get("mnemonic")
                or attr.get("code")
                or attr.get("symbol")
                or nom
            )
            prix = _num(attr.get("coursCourant"))
            if not ticker or prix is None:
                continue
            ticker = str(ticker).upper().strip()
            var = _num(attr.get("varVeille")) or 0.0
            ref = _num(attr.get("staticReferencePrice"))
            actions.append(
                Action(
                    ticker=ticker,
                    nom=str(nom or ticker),
                    isin=attr.get("isin") or attr.get("codeIsin"),
                    secteur=attr.get("secteur") or attr.get("sector"),
                    statut=attr.get("etatCotVal"),
                    dernier_cours=prix,
                    variation_pct=var,
                    variation_abs=(prix - ref) if ref is not None else None,
                    ouverture=_num(attr.get("openingPrice")),
                    plus_haut=_num(attr.get("highPrice")),
                    plus_bas=_num(attr.get("lowPrice")),
                    cours_reference=ref,
                    volume=_num(attr.get("cumulVolumeEchange")),
                    quantite=_num(attr.get("cumulTitresEchanges")),
                    capitalisation=_num(attr.get("capitalisation")),
                    source="bvc",
                )
            )
        if not actions:
            raise ScraperError("Widget BVC trouvé mais liste d'actions vide / colonnes inattendues")
        return actions
    raise ScraperError("Widget bourse_data_listing:marches-actions introuvable (structure HTML/JSON changée)")


def parse_bvc_indices(payload: Any) -> list[Indice]:
    """Extrait MASI et MADEX depuis grouped_index_watch."""
    categories = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(categories, list):
        return []
    wanted = {"MASI", "MADEX"}
    found: list[Indice] = []
    seen: set[str] = set()
    for category in categories:
        for item in category.get("items") or []:
            url = str(item.get("index_url") or "")
            code = (url.rstrip("/").split("/")[-1] if url else str(item.get("index") or "")).upper()
            label = str(item.get("index") or code).upper()
            if code not in wanted and label not in wanted:
                continue
            key = code if code in wanted else label
            if key in seen:
                continue
            valeur = _num(item.get("field_index_value"))
            if valeur is None:
                continue
            seen.add(key)
            found.append(
                Indice(
                    code=key,
                    nom=str(item.get("index") or key),
                    valeur=valeur,
                    variation_pct=_num(item.get("field_var_veille")) or 0.0,
                    plus_haut=_num(item.get("field_index_high_value")),
                    plus_bas=_num(item.get("field_index_low_value")),
                    cours_veille=_num(item.get("veille")),
                    source="bvc",
                )
            )
    return found


def parse_bvc_index_watch(payload: Any) -> Optional[Indice]:
    for indice in parse_bvc_indices(payload):
        if indice.code == "MASI":
            return indice
    return None


def extract_build_id(html: str) -> Optional[str]:
    match = re.search(
        r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
        html,
        flags=re.DOTALL,
    )
    if not match:
        return None
    data = json.loads(match.group(1))
    build_id = data.get("buildId")
    return str(build_id) if build_id else None


def fetch_from_bvc() -> SnapshotMarche:
    last_error: Optional[Exception] = None
    for verify in (True, False):
        try:
            with _client(verify=verify) as client:
                home = client.get(f"{BVC_ORIGIN}/fr", headers={**HEADERS, "Referer": f"{BVC_ORIGIN}/fr"})
                if home.status_code != 200:
                    raise ScraperError(f"Page d'accueil BVC HTTP {home.status_code}")
                build_id = extract_build_id(home.text)
                if not build_id:
                    raise ScraperError(
                        "Script __NEXT_DATA__ absent (WAF TSPD / page challenge). "
                        "Le HTML public n'embarque pas la cote."
                    )
                listing = client.get(
                    f"{BVC_ORIGIN}/_next/data/{build_id}{LISTING_PATH}.json",
                    headers={**HEADERS, "Referer": f"{BVC_ORIGIN}{LISTING_PATH}"},
                )
                if listing.status_code != 200:
                    raise ScraperError(f"JSON listing BVC HTTP {listing.status_code}")
                actions = parse_bvc_listing_payload(listing.json())
                masi = madex = None
                idx = client.get(
                    f"{BVC_ORIGIN}/api/proxy/fr/api/bourse/dashboard/grouped_index_watch",
                    headers={
                        **HEADERS,
                        "Accept": "application/vnd.api+json",
                        "Referer": f"{BVC_ORIGIN}/fr/live-market/marche-cash/indices",
                    },
                )
                if idx.status_code == 200:
                    for indice in parse_bvc_indices(idx.json()):
                        if indice.code == "MASI":
                            masi = indice
                        elif indice.code == "MADEX":
                            madex = indice
                return SnapshotMarche(
                    scraped_at=_now(),
                    source="bvc",
                    delay_minutes=15,
                    actions=actions,
                    masi=masi,
                    madex=madex,
                )
        except ScraperError as exc:
            last_error = exc
            logger.warning("BVC: %s", exc)
            break
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            logger.warning("BVC tentative verify=%s: %s", verify, exc)
    raise ScraperError(str(last_error) if last_error else "BVC indisponible")


def _wafa_select(client: httpx.Client, token: str, name: str, params: list[dict[str, str]]) -> list[dict[str, Any]]:
    body: dict[str, Any] = {
        "ACTIONS": [
            {
                "ACTION": {"NAME": name, "TYPE": "SELECT", "VALUE": name},
                **({"PARAMS": params} if params else {}),
            }
        ]
    }
    res = client.post(
        f"{WAFA_ORIGIN}/api/proxy/data/JNNJ",
        headers={
            **HEADERS,
            "Content-Type": "application/json",
            "Origin": WAFA_ORIGIN,
            "Referer": f"{WAFA_ORIGIN}/fr/market-tracking",
            "x-proxy-token": token,
        },
        json=body,
    )
    if res.status_code != 200:
        raise ScraperError(f"WafaBourse {name} HTTP {res.status_code}")
    payload = res.json()
    action = (payload[0] if payload else {}).get(name) or {}
    if not action.get("Valid"):
        raise ScraperError(f"WafaBourse {name} a renvoyé Valid=false")
    return action.get("Data") or []


def _wafa_indice(client: httpx.Client, token: str, code: str) -> Optional[Indice]:
    try:
        idx_rows = _wafa_select(
            client,
            token,
            "INDICE-SYNTHESE",
            [{"NAME": "Indice_", "TYPE": "S", "VALUE": code}],
        )
    except ScraperError as exc:
        logger.warning("WafaBourse indice %s: %s", code, exc)
        return None
    if not idx_rows:
        return None
    row = idx_rows[0]
    valeur = _num(row.get("Cours"))
    if valeur is None:
        return None
    return Indice(
        code=code.upper(),
        nom=str(row.get("Libelle") or code),
        valeur=valeur,
        variation_pct=_num(row.get("VariationP")) or 0.0,
        variation_abs=_num(row.get("VariationV")),
        plus_haut=_num(row.get("PlusHaut")),
        plus_bas=_num(row.get("PlusBas")),
        cours_veille=_num(row.get("CoursVeille")),
        source="wafabourse",
    )


def fetch_from_wafabourse() -> SnapshotMarche:
    with _client(verify=True) as client:
        token_res = client.get(
            f"{WAFA_ORIGIN}/api/proxy/token",
            headers={**HEADERS, "Origin": WAFA_ORIGIN, "Referer": f"{WAFA_ORIGIN}/fr/market-tracking"},
        )
        if token_res.status_code != 200:
            raise ScraperError(f"Jeton WafaBourse HTTP {token_res.status_code}")
        token = token_res.json().get("token")
        if not token:
            raise ScraperError("Jeton WafaBourse vide")

        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for stock_type in ("1", "2", "5"):
            chunk = _wafa_select(
                client,
                token,
                "MARKET-LIST-SYMBOL",
                [
                    {"NAME": "TypeStocks_", "TYPE": "I", "VALUE": stock_type},
                    {"NAME": "NumseqMin_", "TYPE": "I", "VALUE": "0"},
                    {"NAME": "NumseqMax_", "TYPE": "I", "VALUE": "0"},
                ],
            )
            for row in chunk:
                ticker = str(row.get("Symbol") or "").upper()
                if ticker and ticker not in seen:
                    seen.add(ticker)
                    rows.append(row)

        actions: list[Action] = []
        for row in rows:
            ticker = str(row.get("Symbol") or "").upper()
            prix = _num(row.get("Cours"))
            if not ticker or prix is None:
                continue
            ref = _num(row.get("CoursDeReferance"))
            var = _num(row.get("Variation")) or 0.0
            actions.append(
                Action(
                    ticker=ticker,
                    nom=str(row.get("Libelle") or ticker),
                    statut=(str(row["Etat"]) if row.get("Etat") else None),
                    dernier_cours=prix,
                    variation_pct=var,
                    variation_abs=(prix - ref) if ref is not None else None,
                    ouverture=_num(row.get("Ouverture")),
                    plus_haut=_num(row.get("PlusHaut")),
                    plus_bas=_num(row.get("PlusBas")),
                    cours_reference=ref,
                    volume=_num(row.get("Volumes")),
                    quantite=_num(row.get("QteEchangee")),
                    horodatage=str(row.get("DateDernierCours") or None),
                    source="wafabourse",
                )
            )
        if not actions:
            raise ScraperError("WafaBourse a renvoyé une cote vide")

        masi = _wafa_indice(client, token, "MASI")
        madex = _wafa_indice(client, token, "MADEX")

        return SnapshotMarche(
            scraped_at=_now(),
            source="wafabourse",
            delay_minutes=15,
            actions=actions,
            masi=masi,
            madex=madex,
        )


def fetch_snapshot() -> SnapshotMarche:
    """Essaie BVC, puis WafaBourse (même différé public 15 min)."""
    try:
        return fetch_from_bvc()
    except ScraperError as exc:
        logger.warning("BVC inaccessible (%s) — fallback WafaBourse", exc)
        try:
            snap = fetch_from_wafabourse()
            snap.source = "wafabourse (fallback BVC)"
            return snap
        except ScraperError as wafa_exc:
            raise ScraperError(
                f"Aucune source disponible. BVC: {exc}. WafaBourse: {wafa_exc}"
            ) from wafa_exc
