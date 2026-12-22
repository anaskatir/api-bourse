"""Lecture légère d'actus Google News pour le filtre Essai (titres FR)."""

from __future__ import annotations

import logging
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

logger = logging.getLogger(__name__)

NEGATIFS = (
    "baisse",
    "chute",
    "plonge",
    "effondre",
    "perte",
    "pertes",
    "déficit",
    "deficit",
    "amende",
    "scandale",
    "fraude",
    "plainte",
    "licenciement",
    "avertissement",
    "sanction",
    "recul",
    "contraction",
    "faillite",
)
POSITIFS = (
    "hausse",
    "bond",
    "bénéfice",
    "benefice",
    "profit",
    "dividende",
    "record",
    "contrat",
    "croissance",
    "progression",
    "performance",
    "expansion",
    "investissement",
)


def _norm(texte: str) -> str:
    import unicodedata

    return "".join(
        c for c in unicodedata.normalize("NFD", texte.lower()) if unicodedata.category(c) != "Mn"
    )


def score_titre(titre: str) -> int:
    t = _norm(titre)
    score = 0
    for w in NEGATIFS:
        if _norm(w) in t:
            score -= 2
    for w in POSITIFS:
        if _norm(w) in t:
            score += 2
    return score


def fetch_titres_news(ticker: str, nom: str, limit: int = 5) -> list[str]:
    q = f'({ticker} OR "{nom}") (bourse OR Casablanca OR Maroc OR action OR dividende OR résultat)'
    url = (
        "https://news.google.com/rss/search?q="
        + urllib.parse.quote(q)
        + "&hl=fr&gl=MA&ceid=MA:fr"
    )
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "CasaBourseEssai/1.0", "Accept": "application/rss+xml"},
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            xml = resp.read()
        root = ET.fromstring(xml)
        titres: list[str] = []
        for item in root.findall(".//item"):
            title_el = item.find("title")
            if title_el is not None and title_el.text:
                titres.append(re.sub(r"<[^>]+>", "", title_el.text).strip())
            if len(titres) >= limit:
                break
        return titres
    except Exception:  # noqa: BLE001
        logger.warning("News indisponibles pour %s", ticker, exc_info=True)
        return []


def lire_news(ticker: str, nom: str) -> dict:
    titres = fetch_titres_news(ticker, nom)
    if not titres:
        return {
            "polarite": "neutre",
            "score": 0,
            "titre": None,
            "resume": "aucune actu récente trouvée",
        }
    score = sum(score_titre(t) for t in titres)
    polarite = "negative" if score <= -2 else "positive" if score >= 2 else "neutre"
    titre = titres[0]
    if polarite == "negative":
        resume = f"actu négative (score {score}) : « {titre} »"
    elif polarite == "positive":
        resume = f"actu positive (score {score}) : « {titre} »"
    else:
        resume = f"actu neutre / mixte (score {score}) : « {titre} »"
    return {"polarite": polarite, "score": score, "titre": titre, "resume": resume}
