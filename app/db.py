"""Persistance SQLite : snapshots intra-jour, barres quotidiennes, indices, portefeuille simulé."""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import Date, DateTime, Float, Integer, String, UniqueConstraint, create_engine, func, select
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
    _Session = sessionmaker(_engine, expire_on_commit=False)
    _backfill_daily_from_quotes()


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
    with SessionLocal() as session:
        rows = session.execute(select(DailyBar).order_by(DailyBar.ticker.asc(), DailyBar.date.asc())).scalars().all()
    by_ticker: dict[str, list[PointHistorique]] = {}
    for row in rows:
        by_ticker.setdefault(row.ticker, []).append(_bar_to_point(row))
    return by_ticker


def latest_noms_by_ticker() -> dict[str, str]:
    """Dernier libellé connu par ticker (table quotes), repli = ticker."""
    SessionLocal = _session()
    with SessionLocal() as session:
        rows = session.execute(
            select(QuoteRow.ticker, QuoteRow.nom).order_by(QuoteRow.scraped_at.desc())
        ).all()
    noms: dict[str, str] = {}
    for ticker, nom in rows:
        if ticker not in noms and nom:
            noms[ticker] = str(nom)
    return noms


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
