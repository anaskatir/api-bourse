"""Configuration via variables d'environnement (.env supporté)."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


class Settings:
    """Variables lues au démarrage (reload du process requis après changement)."""

    environment: str = os.getenv("ENVIRONMENT", "development").strip().lower()
    db_path: Path = Path(os.getenv("CASA_BOURSE_DB_PATH", str(PROJECT_ROOT / "data" / "cote.db")))
    skip_scheduler: bool = _bool(os.getenv("CASA_BOURSE_SKIP_SCHEDULER"), default=False)
    log_level: str = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    port: int = int(os.getenv("PORT", "8000"))

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


settings = Settings()
