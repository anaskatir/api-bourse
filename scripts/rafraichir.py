"""Scrape immédiat de la cote (peuple le cache et SQLite).

Usage, depuis la racine du projet API :

    .venv\\Scripts\\python scripts/rafraichir.py

Si les sites sources sont injoignables, affiche le repli SQLite s'il existe.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

from app.db import init_db, snapshot_depuis_base  # noqa: E402
from app.scheduler import refresh_market  # noqa: E402
from app.scraper import ScraperError  # noqa: E402


def main() -> int:
    init_db()
    try:
        snap = refresh_market(force=True)
        print(f"OK  {len(snap.actions)} actions via {snap.source}")
        if snap.masi:
            print(f"    MASI {snap.masi.valeur}")
        return 0
    except ScraperError as exc:
        print(f"Scrape en échec : {exc}")
        repli = snapshot_depuis_base()
        if repli:
            print(f"Repli SQLite : {len(repli.actions)} actions ({repli.source})")
            return 0
        print("Base locale vide : pas de cote à servir.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
