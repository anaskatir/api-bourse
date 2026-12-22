"""Importe les CSV du ZIP Kaggle CSE dans daily_bars.

N'écrase pas une séance déjà présente (INSERT OR IGNORE sur ticker + date).
Les clôtures Wafabourse déjà en base restent donc intactes.

Usage :
  python scripts/import_kaggle_bars.py --zip archive.zip --db data/cote.db
  python scripts/import_kaggle_bars.py --zip archive.zip --dry-run
"""

from __future__ import annotations

import argparse
import csv
import sqlite3
import zipfile
from datetime import datetime, timezone
from pathlib import Path


SOURCE = "kaggle-cse"


def _f(value: str) -> float | None:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    if n != n:  # NaN
        return None
    return n


def iter_stock_rows(zf: zipfile.ZipFile):
    names = [
        n
        for n in zf.namelist()
        if n.replace("\\", "/").startswith("cse-data/stock/") and n.lower().endswith(".csv")
    ]
    for name in sorted(names):
        ticker = Path(name).stem.upper()
        with zf.open(name) as raw:
            text = (line.decode("utf-8-sig") for line in raw)
            reader = csv.DictReader(text)
            prev_close: float | None = None
            for row in reader:
                day = (row.get("Time") or "").strip()[:10]
                close = _f(row.get("Close") or "")
                if len(day) != 10 or close is None or close <= 0:
                    continue
                if prev_close and prev_close > 0:
                    variation = (close - prev_close) / prev_close * 100.0
                else:
                    variation = 0.0
                prev_close = close
                yield (
                    ticker,
                    day,
                    close,
                    close,
                    round(variation, 4),
                    _f(row.get("Open") or ""),
                    _f(row.get("High") or ""),
                    _f(row.get("Low") or ""),
                    _f(row.get("Volume") or ""),
                    SOURCE,
                )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--zip", dest="zip_path", required=True)
    parser.add_argument("--db", dest="db_path", default="")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    zip_path = Path(args.zip_path)
    if not zip_path.is_file():
        raise SystemExit(f"ZIP introuvable : {zip_path}")

    now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
    inserted = 0
    skipped = 0
    tickers: set[str] = set()

    with zipfile.ZipFile(zip_path) as zf:
        rows = list(iter_stock_rows(zf))

    print(f"CSV actions : {len({r[0] for r in rows})} tickers, {len(rows)} séances")
    if rows:
        print(f"Exemple de dates lues : {rows[0][1]} .. {rows[-1][1]}")

    if args.dry_run:
        print("Dry-run : aucune écriture.")
        return

    if not args.db_path:
        raise SystemExit("Précise --db data/cote.db (ou le chemin de la base VM).")

    db_path = Path(args.db_path)
    if not db_path.is_file():
        raise SystemExit(f"Base introuvable : {db_path}")

    conn = sqlite3.connect(db_path)
    try:
        before = conn.execute("SELECT COUNT(*) FROM daily_bars").fetchone()[0]
        conn.execute("BEGIN")
        for row in rows:
            tickers.add(row[0])
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO daily_bars (
                    ticker, date, cours_cloture, cours_courant, variation,
                    ouverture, plus_haut, plus_bas, volume, capitalisation,
                    source, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (*row, now),
            )
            if cur.rowcount == 1:
                inserted += 1
            else:
                skipped += 1
        conn.commit()
        after = conn.execute("SELECT COUNT(*) FROM daily_bars").fetchone()[0]
    finally:
        conn.close()

    print(f"Insérées : {inserted}")
    print(f"Déjà présentes (non écrasées) : {skipped}")
    print(f"daily_bars : {before} → {after}")
    print(f"Tickers lus : {len(tickers)}")


if __name__ == "__main__":
    main()
