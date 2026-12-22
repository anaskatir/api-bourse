"""Persistance SQLite : snapshots intra-jour, barres quotidiennes, indices, portefeuille simulé."""

from __future__ import annotations

import csv
import logging
import os
from datetime import date, datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import Date, DateTime, Float, Integer, String, Text, UniqueConstraint, create_engine, func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from app.models import Action, HistoryCoverage, Indice, PointHistorique, PointIndice, SnapshotMarche

logger = logging.getLogger(__name__)

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "cote.db"
CASABLANCA = ZoneInfo("Africa/Casablanca")
SESSION_OPEN = time(9, 30)
SESSION_CLOSE = time(15, 30)


class Base(DeclarativeBase):
    pass


class QuoteRow(Base):
    """Snapshot intra-jour (audit). Une ligne par scrape × ticker."""

    __tablename__ = "quotes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scraped_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    ticker: Mapped[str] = mapped_column(String(16), index=True)
    nom: Mapped[str] = mapped_column(String(128))
    dernier_cours: Mapped[float] = mapped_column(Float)
    variation_pct: Mapped[float] = mapped_column(Float)
    volume: Mapped[float | None] = mapped_column(Float, nullable=True)
    capitalisation: Mapped[float | None] = mapped_column(Float, nullable=True)
    source: Mapped[str] = mapped_column(String(64))


class DailyBar(Base):
    """Une barre par action et par séance (Casablanca). Upsert à chaque scrape."""

    __tablename__ = "daily_bars"
    __table_args__ = (UniqueConstraint("ticker", "date", name="uq_daily_ticker_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticker: Mapped[str] = mapped_column(String(16), index=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    cours_cloture: Mapped[float] = mapped_column(Float)
    cours_courant: Mapped[float] = mapped_column(Float)
    variation: Mapped[float] = mapped_column(Float)
    # OHLC du jour (nullable : barres antérieures à l'ajout du schéma restent NULL)
    ouverture: Mapped[float | None] = mapped_column(Float, nullable=True)
    plus_haut: Mapped[float | None] = mapped_column(Float, nullable=True)
    plus_bas: Mapped[float | None] = mapped_column(Float, nullable=True)
    volume: Mapped[float | None] = mapped_column(Float, nullable=True)
    capitalisation: Mapped[float | None] = mapped_column(Float, nullable=True)
    source: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class IndexHistory(Base):
    """Historique quotidien MASI / MADEX."""

    __tablename__ = "indices_historique"
    __table_args__ = (UniqueConstraint("code", "date", name="uq_index_code_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(16), index=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    valeur: Mapped[float] = mapped_column(Float)
    variation: Mapped[float] = mapped_column(Float)
    source: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class PositionRow(Base):
    """Lot simulé du portefeuille de suivi. Aucun ordre n'est passé en bourse."""

    __tablename__ = "portefeuille_positions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticker: Mapped[str] = mapped_column(String(16), index=True)
    quantite: Mapped[float] = mapped_column(Float)
    prix_achat: Mapped[float] = mapped_column(Float)
    date_achat: Mapped[date] = mapped_column(Date, index=True)
    date_vente: Mapped[date | None] = mapped_column(Date, nullable=True)
    prix_vente: Mapped[float | None] = mapped_column(Float, nullable=True)
    notes: Mapped[str | None] = mapped_column(String(512), nullable=True)


class EssaiRunRow(Base):
    """Essai paper trading Swing Liquide MASI (`swing_masi`)."""

    __tablename__ = "essai_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    started_at: Mapped[datetime] = mapped_column(DateTime)
    ends_at: Mapped[datetime] = mapped_column(DateTime)
    capital_initial: Mapped[float] = mapped_column(Float)
    cash: Mapped[float] = mapped_column(Float)
    strategie: Mapped[str] = mapped_column(String(32), default="swing_masi")
    status: Mapped[str] = mapped_column(String(16), default="active")  # active | ended | archived
    dernier_jour_applique: Mapped[date | None] = mapped_column(Date, nullable=True)
    frais_pct: Mapped[float] = mapped_column(Float, default=0.60)
    taux_cash_net_annuel: Mapped[float] = mapped_column(Float, default=1.84)
    interets_cumules: Mapped[float] = mapped_column(Float, default=0.0)
    frais_cumules: Mapped[float] = mapped_column(Float, default=0.0)
    n_trades_clotures: Mapped[int] = mapped_column(Integer, default=0)
    n_trades_gagnants: Mapped[int] = mapped_column(Integer, default=0)
    socle_monetaire_pct: Mapped[float] = mapped_column(Float, default=60.0)
    cash_socle: Mapped[float] = mapped_column(Float, default=0.0)
    risk_pct_par_trade: Mapped[float] = mapped_column(Float, default=1.5)
    dividendes_cumules: Mapped[float] = mapped_column(Float, default=0.0)


class EssaiPositionRow(Base):
    __tablename__ = "essai_positions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(Integer, index=True)
    ticker: Mapped[str] = mapped_column(String(16), index=True)
    quantity: Mapped[float] = mapped_column(Float)
    avg_price: Mapped[float] = mapped_column(Float)
    peak_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    entry_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    cost_total: Mapped[float | None] = mapped_column(Float, nullable=True)
    bars_held: Mapped[int] = mapped_column(Integer, default=0)


class EssaiPendingOrderRow(Base):
    """Ordres générés en clôture J pour exécution réaliste à l'ouverture J+1."""

    __tablename__ = "essai_ordres_pending"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(Integer, index=True)
    signal_jour: Mapped[date] = mapped_column(Date, index=True)
    side: Mapped[str] = mapped_column(String(8))  # buy | sell
    ticker: Mapped[str] = mapped_column(String(16), index=True)
    signal_close: Mapped[float] = mapped_column(Float)
    roc60: Mapped[float | None] = mapped_column(Float, nullable=True)
    adv20_mad: Mapped[float | None] = mapped_column(Float, nullable=True)
    atr20: Mapped[float | None] = mapped_column(Float, nullable=True)
    raison: Mapped[str] = mapped_column(String(1024))


class EssaiNavRow(Base):
    """Courbe NAV quotidienne vs MASI pour le suivi d'essai."""

    __tablename__ = "essai_nav_historique"
    __table_args__ = (UniqueConstraint("run_id", "jour", name="uq_essai_nav_run_jour"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(Integer, index=True)
    jour: Mapped[date] = mapped_column(Date, index=True)
    nav: Mapped[float] = mapped_column(Float)
    cash: Mapped[float] = mapped_column(Float)
    valeur_titres: Mapped[float] = mapped_column(Float)
    interets_cumules: Mapped[float] = mapped_column(Float, default=0.0)
    frais_cumules: Mapped[float] = mapped_column(Float, default=0.0)
    masi: Mapped[float | None] = mapped_column(Float, nullable=True)
    masi_mm50: Mapped[float | None] = mapped_column(Float, nullable=True)
    regime_haussier: Mapped[int] = mapped_column(Integer, default=0)
    nb_positions: Mapped[int] = mapped_column(Integer, default=0)


class EssaiEvenementRow(Base):
    __tablename__ = "essai_evenements"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(Integer, index=True)
    at: Mapped[datetime] = mapped_column(DateTime)
    jour: Mapped[date] = mapped_column(Date, index=True)
    kind: Mapped[str] = mapped_column(String(16))  # buy | sell | attente
    ticker: Mapped[str | None] = mapped_column(String(16), nullable=True)
    quantity: Mapped[float | None] = mapped_column(Float, nullable=True)
    price: Mapped[float | None] = mapped_column(Float, nullable=True)
    fees: Mapped[float | None] = mapped_column(Float, nullable=True)
    cash_after: Mapped[float | None] = mapped_column(Float, nullable=True)
    raison: Mapped[str] = mapped_column(String(1024))


class OpcvmCacheRow(Base):
    """Cache persistant du dernier tableau hebdomadaire officiel ASFIM."""

    __tablename__ = "opcvm_cache"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date_tableau: Mapped[str] = mapped_column(String(16), index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime)
    payload_json: Mapped[str] = mapped_column(Text)


_engine = None
_Session: sessionmaker[Session] | None = None


def db_path() -> Path:
    from app.config import settings

    return settings.db_path


def as_casablanca(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(CASABLANCA)


def trading_date_for(dt: datetime) -> date | None:
    """Date de séance (lun–ven). None le week-end — on n'ouvre pas de barre samedi/dimanche."""
    local = as_casablanca(dt)
    if local.weekday() >= 5:
        return None
    return local.date()


def in_market_hours(dt: datetime | None = None) -> bool:
    local = as_casablanca(dt or datetime.now(timezone.utc))
    if local.weekday() >= 5:
        return False
    return SESSION_OPEN <= local.time() <= SESSION_CLOSE


def init_db(path: Path | None = None) -> None:
    global _engine, _Session
    db_file = path or db_path()
    db_file.parent.mkdir(parents=True, exist_ok=True)
    _engine = create_engine(f"sqlite:///{db_file}", future=True)
    # Tables manquantes seulement (ex. portefeuille_positions sur une base déjà en prod).
    Base.metadata.create_all(_engine)
    _migrate_daily_bars_ohlc(_engine)
    _migrate_essai_v4(_engine)
    _Session = sessionmaker(_engine, expire_on_commit=False)
    _backfill_daily_from_quotes()
    if (
        path is None
        and not os.getenv("PYTEST_CURRENT_TEST")
        and os.getenv("CASA_BOURSE_SKIP_MASI_BACKFILL") != "1"
    ):
        _backfill_masi_from_csv()


def _migrate_daily_bars_ohlc(engine) -> None:
    """Ajoute ouverture/plus_haut/plus_bas si absents — sans toucher aux lignes existantes.

    SQLite : ALTER TABLE ADD COLUMN laisse les valeurs existantes à NULL.
    create_all() ne modifie pas une table déjà créée, d'où cette migration explicite.
    """
    with engine.begin() as conn:
        rows = conn.exec_driver_sql("PRAGMA table_info(daily_bars)").fetchall()
        if not rows:
            return
        existing = {row[1] for row in rows}
        for col in ("ouverture", "plus_haut", "plus_bas"):
            if col not in existing:
                conn.exec_driver_sql(f"ALTER TABLE daily_bars ADD COLUMN {col} FLOAT")
                logger.info("Migration daily_bars: colonne %s ajoutée (NULL sur l'historique)", col)


def _migrate_essai_v4(engine) -> None:
    """Migre essai_runs / essai_positions vers le moteur Swing Liquide MASI et archive les anciens essais."""
    run_cols = (
        ("frais_pct", "FLOAT DEFAULT 0.60"),
        ("taux_cash_net_annuel", "FLOAT DEFAULT 1.84"),
        ("interets_cumules", "FLOAT DEFAULT 0.0"),
        ("frais_cumules", "FLOAT DEFAULT 0.0"),
        ("n_trades_clotures", "INTEGER DEFAULT 0"),
        ("n_trades_gagnants", "INTEGER DEFAULT 0"),
        ("socle_monetaire_pct", "FLOAT DEFAULT 0.0"),
        ("cash_socle", "FLOAT DEFAULT 0.0"),
        ("risk_pct_par_trade", "FLOAT DEFAULT 1.5"),
        ("dividendes_cumules", "FLOAT DEFAULT 0.0"),
    )
    pos_cols = (
        ("peak_price", "FLOAT"),
        ("entry_date", "DATE"),
        ("cost_total", "FLOAT"),
        ("bars_held", "INTEGER DEFAULT 0"),
    )
    pending_cols = (("atr20", "FLOAT"),)
    with engine.begin() as conn:
        rows = conn.exec_driver_sql("PRAGMA table_info(essai_runs)").fetchall()
        if rows:
            existing_run = {row[1] for row in rows}
            for col, spec in run_cols:
                if col not in existing_run:
                    conn.exec_driver_sql(f"ALTER TABLE essai_runs ADD COLUMN {col} {spec}")
            conn.exec_driver_sql(
                "UPDATE essai_runs SET status = 'archived' "
                "WHERE strategie != 'swing_masi' AND status IN ('active', 'ended')"
            )
        p_rows = conn.exec_driver_sql("PRAGMA table_info(essai_positions)").fetchall()
        if p_rows:
            existing_pos = {row[1] for row in p_rows}
            for col, spec in pos_cols:
                if col not in existing_pos:
                    conn.exec_driver_sql(f"ALTER TABLE essai_positions ADD COLUMN {col} {spec}")
        o_rows = conn.exec_driver_sql("PRAGMA table_info(essai_ordres_pending)").fetchall()
        if o_rows:
            existing_ord = {row[1] for row in o_rows}
            for col, spec in pending_cols:
                if col not in existing_ord:
                    conn.exec_driver_sql(f"ALTER TABLE essai_ordres_pending ADD COLUMN {col} {spec}")
        nav_rows_info = conn.exec_driver_sql("PRAGMA table_info(essai_nav_historique)").fetchall()
        if nav_rows_info:
            existing_nav = {row[1] for row in nav_rows_info}
            if "nb_positions" not in existing_nav:
                conn.exec_driver_sql("ALTER TABLE essai_nav_historique ADD COLUMN nb_positions INTEGER DEFAULT 0")


def _backfill_masi_from_csv() -> None:
    """Injecte l'historique MASI 2012-2026 si moins de 500 séances MASI sont présentes."""
    csv_path = Path(__file__).resolve().parent / "data" / "masi_2012_2026.csv"
    if not csv_path.is_file():
        return
    SessionLocal = _session()
    with SessionLocal() as session:
        count_masi = session.execute(
            select(func.count()).select_from(IndexHistory).where(IndexHistory.code == "MASI")
        ).scalar_one()
        if (count_masi or 0) >= 500:
            return
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        prev_close: float | None = None
        inserted = 0
        with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                day_str = (row.get("Time") or "").strip()[:10]
                try:
                    val = float(row.get("Close") or "")
                except (TypeError, ValueError):
                    continue
                if len(day_str) != 10 or val <= 0:
                    continue
                day = date.fromisoformat(day_str)
                var = ((val - prev_close) / prev_close * 100.0) if (prev_close and prev_close > 0) else 0.0
                prev_close = val
                stmt = sqlite_insert(IndexHistory).values(
                    code="MASI",
                    date=day,
                    valeur=val,
                    variation=round(var, 4),
                    source="kaggle-cse",
                    updated_at=now,
                ).on_conflict_do_nothing(index_elements=["code", "date"])
                res = session.execute(stmt)
                if res.rowcount == 1:
                    inserted += 1
        session.commit()
        if inserted:
            logger.info("Backfill MASI CSV: %s séances insérées", inserted)


def _session() -> sessionmaker[Session]:
    if _Session is None:
        init_db()
    assert _Session is not None
    return _Session


def persist_snapshot(snapshot: SnapshotMarche) -> None:
    """Écrit les snapshots intra-jour et upsert les barres quotidiennes + indices."""
    SessionLocal = _session()
    scraped = snapshot.scraped_at.replace(tzinfo=None) if snapshot.scraped_at.tzinfo else snapshot.scraped_at
    day = trading_date_for(snapshot.scraped_at)
    with SessionLocal() as session:
        for action in snapshot.actions:
            session.add(
                QuoteRow(
                    scraped_at=scraped,
                    ticker=action.ticker,
                    nom=action.nom,
                    dernier_cours=action.dernier_cours,
                    variation_pct=action.variation_pct,
                    volume=action.volume,
                    capitalisation=action.capitalisation,
                    source=snapshot.source,
                )
            )
            if day is not None:
                _upsert_daily(
                    session,
                    ticker=action.ticker,
                    day=day,
                    cours=action.dernier_cours,
                    variation=action.variation_pct,
                    ouverture=action.ouverture,
                    plus_haut=action.plus_haut,
                    plus_bas=action.plus_bas,
                    volume=action.volume,
                    capitalisation=action.capitalisation,
                    source=snapshot.source,
                    updated_at=scraped,
                )
        for indice in (snapshot.masi, snapshot.madex):
            if indice is not None and day is not None:
                _upsert_index(
                    session,
                    code=indice.code.upper(),
                    day=day,
                    valeur=indice.valeur,
                    variation=indice.variation_pct,
                    source=snapshot.source,
                    updated_at=scraped,
                )
        session.commit()


def _upsert_daily(
    session: Session,
    *,
    ticker: str,
    day: date,
    cours: float,
    variation: float,
    volume: float | None,
    capitalisation: float | None,
    source: str,
    updated_at: datetime,
    ouverture: float | None = None,
    plus_haut: float | None = None,
    plus_bas: float | None = None,
) -> None:
    stmt = sqlite_insert(DailyBar).values(
        ticker=ticker.upper(),
        date=day,
        cours_cloture=cours,
        cours_courant=cours,
        variation=variation,
        ouverture=ouverture,
        plus_haut=plus_haut,
        plus_bas=plus_bas,
        volume=volume,
        capitalisation=capitalisation,
        source=source,
        updated_at=updated_at,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["ticker", "date"],
        set_={
            "cours_cloture": stmt.excluded.cours_cloture,
            "cours_courant": stmt.excluded.cours_courant,
            "variation": stmt.excluded.variation,
            "ouverture": stmt.excluded.ouverture,
            "plus_haut": stmt.excluded.plus_haut,
            "plus_bas": stmt.excluded.plus_bas,
            "volume": stmt.excluded.volume,
            "capitalisation": stmt.excluded.capitalisation,
            "source": stmt.excluded.source,
            "updated_at": stmt.excluded.updated_at,
        },
    )
    session.execute(stmt)


def _upsert_index(
    session: Session,
    *,
    code: str,
    day: date,
    valeur: float,
    variation: float,
    source: str,
    updated_at: datetime,
) -> None:
    stmt = sqlite_insert(IndexHistory).values(
        code=code,
        date=day,
        valeur=valeur,
        variation=variation,
        source=source,
        updated_at=updated_at,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["code", "date"],
        set_={
            "valeur": stmt.excluded.valeur,
            "variation": stmt.excluded.variation,
            "source": stmt.excluded.source,
            "updated_at": stmt.excluded.updated_at,
        },
    )
    session.execute(stmt)


def _backfill_daily_from_quotes() -> None:
    """Si daily_bars est vide, agrège les snapshots quotes déjà stockés (dernier cours du jour)."""
    SessionLocal = _session()
    with SessionLocal() as session:
        existing = session.execute(select(func.count()).select_from(DailyBar)).scalar_one()
        if existing:
            return
        rows = session.execute(select(QuoteRow).order_by(QuoteRow.scraped_at.asc())).scalars().all()
        if not rows:
            return
        for row in rows:
            day = trading_date_for(row.scraped_at)
            if day is None:
                continue
            _upsert_daily(
                session,
                ticker=row.ticker,
                day=day,
                cours=row.dernier_cours,
                variation=row.variation_pct,
                volume=row.volume,
                capitalisation=row.capitalisation,
                source=row.source,
                updated_at=row.scraped_at,
            )
        session.commit()
        n = session.execute(select(func.count()).select_from(DailyBar)).scalar_one()
        logger.info("Backfill daily_bars depuis quotes: %s barres", n)


def history_for(
    ticker: str,
    date_from: datetime | date | None = None,
    date_to: datetime | date | None = None,
) -> list[PointHistorique]:
    SessionLocal = _session()
    key = ticker.upper()
    stmt = select(DailyBar).where(DailyBar.ticker == key).order_by(DailyBar.date.asc())
    d0 = _as_date(date_from)
    d1 = _as_date(date_to)
    if d0:
        stmt = stmt.where(DailyBar.date >= d0)
    if d1:
        stmt = stmt.where(DailyBar.date <= d1)
    with SessionLocal() as session:
        rows = session.execute(stmt).scalars().all()
        return [_bar_to_point(row) for row in rows]


def all_history_by_ticker() -> dict[str, list[PointHistorique]]:
    """Charge toutes les barres quotidiennes en une requête, groupées par ticker."""
    SessionLocal = _session()
    by_ticker: dict[str, list[PointHistorique]] = {}
    with SessionLocal() as session:
        rows = session.execute(select(DailyBar).order_by(DailyBar.ticker.asc(), DailyBar.date.asc())).scalars().all()
        for row in rows:
            by_ticker.setdefault(row.ticker, []).append(_bar_to_point(row))
    return by_ticker


def all_history_window(
    date_from: date,
    date_to: date | None = None,
) -> dict[str, list[PointHistorique]]:
    """Charge uniquement les barres d'une fenêtre récente (optimisé pour le moteur Swing)."""
    SessionLocal = _session()
    stmt = (
        select(DailyBar)
        .where(DailyBar.date >= date_from)
        .order_by(DailyBar.ticker.asc(), DailyBar.date.asc())
    )
    if date_to is not None:
        stmt = stmt.where(DailyBar.date <= date_to)
    by_ticker: dict[str, list[PointHistorique]] = {}
    with SessionLocal() as session:
        rows = session.execute(stmt).scalars().all()
        for row in rows:
            by_ticker.setdefault(row.ticker, []).append(_bar_to_point(row))
    return by_ticker


def load_scan_rows() -> list[tuple]:
    """Colonnes OHLC utiles au scan, sans charger les objets ORM complets."""
    SessionLocal = _session()
    with SessionLocal() as session:
        rows = session.execute(
            select(
                DailyBar.ticker,
                DailyBar.date,
                DailyBar.cours_cloture,
                DailyBar.plus_haut,
                DailyBar.plus_bas,
                DailyBar.volume,
            ).order_by(DailyBar.ticker.asc(), DailyBar.date.asc())
        ).all()
    return list(rows)


def latest_noms_by_ticker() -> dict[str, str]:
    """Dernier libellé connu par ticker (table quotes), repli = ticker."""
    SessionLocal = _session()
    with SessionLocal() as session:
        latest = (
            select(QuoteRow.ticker, func.max(QuoteRow.id).label("id")).group_by(QuoteRow.ticker).subquery()
        )
        rows = session.execute(
            select(QuoteRow.ticker, QuoteRow.nom).join(latest, QuoteRow.id == latest.c.id)
        ).all()
    return {ticker: str(nom) for ticker, nom in rows if nom}


def _bar_to_point(row: DailyBar) -> PointHistorique:
    return PointHistorique(
        ticker=row.ticker,
        date=row.date,
        cours_cloture=row.cours_cloture,
        cours_courant=row.cours_courant,
        variation=row.variation,
        ouverture=row.ouverture,
        plus_haut=row.plus_haut,
        plus_bas=row.plus_bas,
        volume=row.volume,
        capitalisation=row.capitalisation,
        source=row.source,
    )


def index_history_for(
    code: str,
    date_from: datetime | date | None = None,
    date_to: datetime | date | None = None,
) -> list[PointIndice]:
    SessionLocal = _session()
    key = code.upper()
    stmt = select(IndexHistory).where(IndexHistory.code == key).order_by(IndexHistory.date.asc())
    d0 = _as_date(date_from)
    d1 = _as_date(date_to)
    if d0:
        stmt = stmt.where(IndexHistory.date >= d0)
    if d1:
        stmt = stmt.where(IndexHistory.date <= d1)
    with SessionLocal() as session:
        rows = session.execute(stmt).scalars().all()
        return [
            PointIndice(
                code=row.code,
                date=row.date,
                valeur=row.valeur,
                variation=row.variation,
                source=row.source,
            )
            for row in rows
        ]


def history_coverage() -> HistoryCoverage:
    SessionLocal = _session()
    with SessionLocal() as session:
        n_seances = session.execute(select(func.count(func.distinct(DailyBar.date)))).scalar_one()
        n_tickers = session.execute(select(func.count(func.distinct(DailyBar.ticker)))).scalar_one()
        n_indices = session.execute(select(func.count(func.distinct(IndexHistory.code)))).scalar_one()
        dmin = session.execute(select(func.min(DailyBar.date))).scalar_one()
        dmax = session.execute(select(func.max(DailyBar.date))).scalar_one()
        return HistoryCoverage(
            n_seances=int(n_seances or 0),
            date_debut=dmin,
            date_fin=dmax,
            n_tickers=int(n_tickers or 0),
            n_indices=int(n_indices or 0),
        )


def snapshot_depuis_base() -> SnapshotMarche | None:
    """Reconstruit une cote à partir de la dernière séance SQLite.

    Sert de repli local quand le scrape live échoue ou n'a pas encore fini :
    `/actions` ne lit pas la base directement, uniquement le cache mémoire.
    """
    SessionLocal = _session()
    with SessionLocal() as session:
        jour = session.execute(select(func.max(DailyBar.date))).scalar_one()
        if jour is None:
            return None
        barres = session.execute(select(DailyBar).where(DailyBar.date == jour)).scalars().all()
        if not barres:
            return None

        noms: dict[str, str] = {}
        for ticker, nom in session.execute(
            select(QuoteRow.ticker, QuoteRow.nom).order_by(QuoteRow.scraped_at.desc())
        ):
            if ticker not in noms:
                noms[ticker] = nom

        actions = [
            Action(
                ticker=barre.ticker,
                nom=noms.get(barre.ticker, barre.ticker),
                dernier_cours=barre.cours_courant,
                variation_pct=barre.variation,
                volume=barre.volume,
                capitalisation=barre.capitalisation,
                source=barre.source,
            )
            for barre in sorted(barres, key=lambda b: b.ticker)
        ]

        def indice(code: str) -> Indice | None:
            row = session.execute(
                select(IndexHistory)
                .where(IndexHistory.code == code)
                .order_by(IndexHistory.date.desc())
                .limit(1)
            ).scalar_one_or_none()
            if row is None:
                return None
            return Indice(
                code=row.code,
                nom=row.code,
                valeur=row.valeur,
                variation_pct=row.variation,
                source=row.source,
            )

        scraped = max((b.updated_at for b in barres), default=datetime.now(timezone.utc))
        if scraped.tzinfo is None:
            scraped = scraped.replace(tzinfo=timezone.utc)

        return SnapshotMarche(
            scraped_at=scraped,
            source="sqlite (repli local)",
            delay_minutes=15,
            actions=actions,
            masi=indice("MASI"),
            madex=indice("MADEX"),
        )


def _as_date(value: datetime | date | None) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    return value


def ticker_historise(ticker: str) -> bool:
    SessionLocal = _session()
    with SessionLocal() as session:
        row = session.execute(
            select(DailyBar.id).where(DailyBar.ticker == ticker.upper()).limit(1)
        ).first()
        return row is not None


def dernier_cours(ticker: str) -> float | None:
    points = history_for(ticker)
    if not points:
        return None
    return points[-1].cours_courant


def list_positions() -> list[PositionRow]:
    SessionLocal = _session()
    with SessionLocal() as session:
        stmt = select(PositionRow).order_by(
            PositionRow.date_vente.is_(None).desc(),
            PositionRow.date_achat.desc(),
            PositionRow.id.desc(),
        )
        return list(session.execute(stmt).scalars().all())


def get_position(position_id: int) -> PositionRow | None:
    SessionLocal = _session()
    with SessionLocal() as session:
        return session.get(PositionRow, position_id)


def create_position(
    *,
    ticker: str,
    quantite: float,
    prix_achat: float,
    date_achat: date,
    notes: str | None,
) -> PositionRow:
    row = PositionRow(
        ticker=ticker.upper(),
        quantite=quantite,
        prix_achat=prix_achat,
        date_achat=date_achat,
        notes=notes,
    )
    SessionLocal = _session()
    with SessionLocal() as session:
        session.add(row)
        session.commit()
        session.refresh(row)
        session.expunge(row)
        return row


def update_position(row: PositionRow) -> PositionRow:
    SessionLocal = _session()
    with SessionLocal() as session:
        merged = session.merge(row)
        session.commit()
        session.refresh(merged)
        session.expunge(merged)
        return merged


def delete_position(position_id: int) -> bool:
    SessionLocal = _session()
    with SessionLocal() as session:
        row = session.get(PositionRow, position_id)
        if row is None:
            return False
        session.delete(row)
        session.commit()
        return True


# --- Essai paper trading -------------------------------------------------


def essai_actif(strategie: str = "swing_masi") -> EssaiRunRow | None:
    SessionLocal = _session()
    with SessionLocal() as session:
        row = session.scalar(
            select(EssaiRunRow)
            .where(EssaiRunRow.status == "active", EssaiRunRow.strategie == strategie)
            .order_by(EssaiRunRow.id.desc())
        )
        if row is None:
            return None
        session.expunge(row)
        return row


def essai_dernier(strategie: str = "swing_masi") -> EssaiRunRow | None:
    """Retourne le dernier run actif ou terminé (hors archivés)."""
    SessionLocal = _session()
    with SessionLocal() as session:
        row = session.scalar(
            select(EssaiRunRow)
            .where(
                EssaiRunRow.strategie == strategie,
                EssaiRunRow.status.in_(("active", "ended")),
            )
            .order_by(EssaiRunRow.id.desc())
        )
        if row is None:
            return None
        session.expunge(row)
        return row


def essai_actifs() -> list[EssaiRunRow]:
    SessionLocal = _session()
    with SessionLocal() as session:
        rows = list(
            session.scalars(
                select(EssaiRunRow)
                .where(EssaiRunRow.status == "active", EssaiRunRow.strategie == "swing_masi")
                .order_by(EssaiRunRow.id.asc())
            )
        )
        for row in rows:
            session.expunge(row)
        return rows


def essai_par_id(run_id: int) -> EssaiRunRow | None:
    SessionLocal = _session()
    with SessionLocal() as session:
        row = session.get(EssaiRunRow, run_id)
        if row is None:
            return None
        session.expunge(row)
        return row


def essai_creer(
    capital: float,
    duree_jours: int,
    strategie: str = "swing_masi",
    *,
    frais_pct: float = 0.60,
    taux_cash_net_annuel: float = 1.84,
    socle_monetaire_pct: float = 60.0,
    risk_pct_par_trade: float = 1.5,
) -> EssaiRunRow:
    SessionLocal = _session()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    from datetime import timedelta

    cash_socle = round(capital * socle_monetaire_pct / 100.0, 2)
    cash_moteur = round(capital - cash_socle, 2)

    with SessionLocal() as session:
        for old in session.scalars(
            select(EssaiRunRow).where(
                EssaiRunRow.status == "active",
                EssaiRunRow.strategie == strategie,
            )
        ):
            old.status = "ended"
        row = EssaiRunRow(
            started_at=now,
            ends_at=now + timedelta(days=duree_jours),
            capital_initial=capital,
            cash=cash_moteur,
            strategie=strategie,
            status="active",
            dernier_jour_applique=None,
            frais_pct=frais_pct,
            taux_cash_net_annuel=taux_cash_net_annuel,
            interets_cumules=0.0,
            frais_cumules=0.0,
            n_trades_clotures=0,
            n_trades_gagnants=0,
            socle_monetaire_pct=socle_monetaire_pct,
            cash_socle=cash_socle,
            risk_pct_par_trade=risk_pct_par_trade,
            dividendes_cumules=0.0,
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        session.expunge(row)
        return row


def essai_archiver_tout(strategie: str = "swing_masi") -> None:
    """Archive tous les runs non archivés pour repartir d'une page vierge."""
    SessionLocal = _session()
    with SessionLocal() as session:
        for row in session.scalars(
            select(EssaiRunRow).where(
                EssaiRunRow.strategie == strategie,
                EssaiRunRow.status != "archived",
            )
        ):
            row.status = "archived"
        session.commit()


def essai_positions(run_id: int) -> list[EssaiPositionRow]:
    SessionLocal = _session()
    with SessionLocal() as session:
        rows = list(
            session.scalars(select(EssaiPositionRow).where(EssaiPositionRow.run_id == run_id))
        )
        for r in rows:
            session.expunge(r)
        return rows


def essai_pending_orders(run_id: int) -> list[EssaiPendingOrderRow]:
    SessionLocal = _session()
    with SessionLocal() as session:
        rows = list(
            session.scalars(
                select(EssaiPendingOrderRow)
                .where(EssaiPendingOrderRow.run_id == run_id)
                .order_by(EssaiPendingOrderRow.id.asc())
            )
        )
        for r in rows:
            session.expunge(r)
        return rows


def essai_nav_historique(run_id: int) -> list[EssaiNavRow]:
    SessionLocal = _session()
    with SessionLocal() as session:
        rows = list(
            session.scalars(
                select(EssaiNavRow)
                .where(EssaiNavRow.run_id == run_id)
                .order_by(EssaiNavRow.jour.asc())
            )
        )
        for r in rows:
            session.expunge(r)
        return rows


def essai_evenements(run_id: int, limit: int = 200) -> list[EssaiEvenementRow]:
    SessionLocal = _session()
    with SessionLocal() as session:
        rows = list(
            session.scalars(
                select(EssaiEvenementRow)
                .where(EssaiEvenementRow.run_id == run_id)
                .order_by(EssaiEvenementRow.id.desc())
                .limit(limit)
            )
        )
        for r in rows:
            session.expunge(r)
        return rows


def essai_sauver_etat(
    run: EssaiRunRow,
    *,
    cash: float | None = None,
    cash_socle: float | None = None,
    status: str | None = None,
    dernier_jour: date | None = None,
    ends_at: datetime | None = None,
    interets_cumules: float | None = None,
    frais_cumules: float | None = None,
    dividendes_cumules: float | None = None,
    n_trades_clotures: int | None = None,
    n_trades_gagnants: int | None = None,
    positions: list[dict] | None = None,
    pending_orders: list[dict] | None = None,
    nav_point: dict | None = None,
    evenement: dict | None = None,
    evenements: list[dict] | None = None,
) -> EssaiRunRow:
    """Met à jour l'état complet d'un run Swing MASI (positions, ordres T+1, NAV, événements)."""
    SessionLocal = _session()
    with SessionLocal() as session:
        row = session.get(EssaiRunRow, run.id)
        if row is None:
            raise ValueError("essai introuvable")
        if cash is not None:
            row.cash = cash
        if cash_socle is not None:
            row.cash_socle = cash_socle
        if status is not None:
            row.status = status
        if dernier_jour is not None:
            row.dernier_jour_applique = dernier_jour
        if ends_at is not None:
            row.ends_at = ends_at
        if interets_cumules is not None:
            row.interets_cumules = interets_cumules
        if frais_cumules is not None:
            row.frais_cumules = frais_cumules
        if dividendes_cumules is not None:
            row.dividendes_cumules = dividendes_cumules
        if n_trades_clotures is not None:
            row.n_trades_clotures = n_trades_clotures
        if n_trades_gagnants is not None:
            row.n_trades_gagnants = n_trades_gagnants
        if positions is not None:
            for old in session.scalars(
                select(EssaiPositionRow).where(EssaiPositionRow.run_id == run.id)
            ):
                session.delete(old)
            for p in positions:
                session.add(
                    EssaiPositionRow(
                        run_id=run.id,
                        ticker=p["ticker"],
                        quantity=p["quantity"],
                        avg_price=p["avg_price"],
                        peak_price=p.get("peak_price", p["avg_price"]),
                        entry_date=p.get("entry_date"),
                        cost_total=p.get("cost_total"),
                        bars_held=p.get("bars_held", 0),
                    )
                )
        if pending_orders is not None:
            for old_o in session.scalars(
                select(EssaiPendingOrderRow).where(EssaiPendingOrderRow.run_id == run.id)
            ):
                session.delete(old_o)
            for o in pending_orders:
                session.add(
                    EssaiPendingOrderRow(
                        run_id=run.id,
                        signal_jour=o["signal_jour"],
                        side=o["side"],
                        ticker=o["ticker"],
                        signal_close=o["signal_close"],
                        roc60=o.get("roc60"),
                        adv20_mad=o.get("adv20_mad"),
                        atr20=o.get("atr20"),
                        raison=o["raison"][:1024],
                    )
                )
        if nav_point is not None:
            stmt_nav = sqlite_insert(EssaiNavRow).values(
                run_id=run.id,
                jour=nav_point["jour"],
                nav=nav_point["nav"],
                cash=nav_point["cash"],
                valeur_titres=nav_point["valeur_titres"],
                interets_cumules=nav_point.get("interets_cumules", 0.0),
                frais_cumules=nav_point.get("frais_cumules", 0.0),
                masi=nav_point.get("masi"),
                masi_mm50=nav_point.get("masi_mm50"),
                regime_haussier=1 if nav_point.get("regime_haussier") else 0,
                nb_positions=int(nav_point.get("nb_positions", 0)),
            ).on_conflict_do_update(
                index_elements=["run_id", "jour"],
                set_={
                    "nav": nav_point["nav"],
                    "cash": nav_point["cash"],
                    "valeur_titres": nav_point["valeur_titres"],
                    "interets_cumules": nav_point.get("interets_cumules", 0.0),
                    "frais_cumules": nav_point.get("frais_cumules", 0.0),
                    "masi": nav_point.get("masi"),
                    "masi_mm50": nav_point.get("masi_mm50"),
                    "regime_haussier": 1 if nav_point.get("regime_haussier") else 0,
                    "nb_positions": int(nav_point.get("nb_positions", 0)),
                },
            )
            session.execute(stmt_nav)
        evs: list[dict] = []
        if evenements:
            evs.extend(evenements)
        if evenement is not None:
            evs.append(evenement)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for ev in evs:
            session.add(
                EssaiEvenementRow(
                    run_id=run.id,
                    at=ev.get("at") or now,
                    jour=ev["jour"],
                    kind=ev["kind"],
                    ticker=ev.get("ticker"),
                    quantity=ev.get("quantity"),
                    price=ev.get("price"),
                    fees=ev.get("fees"),
                    cash_after=ev.get("cash_after"),
                    raison=ev["raison"][:1024],
                )
            )
        session.commit()
        session.refresh(row)
        session.expunge(row)
        return row


def opcvm_cache_lire() -> tuple[str, datetime, str] | None:
    """Retourne (date_tableau, updated_at_utc, payload_json) ou None si absent."""
    SessionLocal = _session()
    with SessionLocal() as session:
        row = session.get(OpcvmCacheRow, 1)
        if row is None:
            return None
        return (row.date_tableau, row.updated_at, row.payload_json)


def opcvm_cache_ecrire(date_tableau: str, payload_json: str) -> None:
    """Enregistre ou remplace le snapshot OPCVM ASFIM dans SQLite."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    SessionLocal = _session()
    with SessionLocal() as session:
        stmt = sqlite_insert(OpcvmCacheRow).values(
            id=1,
            date_tableau=date_tableau,
            updated_at=now,
            payload_json=payload_json,
        ).on_conflict_do_update(
            index_elements=["id"],
            set_={
                "date_tableau": date_tableau,
                "updated_at": now,
                "payload_json": payload_json,
            },
        )
        session.execute(stmt)
        session.commit()
