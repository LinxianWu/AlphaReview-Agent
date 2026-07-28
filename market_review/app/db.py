# ruff: noqa: E501
"""Database primitives and durable snapshot models for the market-review app.

The web service intentionally persists *published inputs* as JSON snapshots.  A
review therefore remains renderable even after a sector universe, a chart, or a
news source changes in a later run.  The relational columns are reserved for
identity, lifecycle, filtering, and lightweight operational reporting.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    relationship,
    sessionmaker,
)
from sqlalchemy.pool import StaticPool


def utc_now() -> datetime:
    """Return an explicit UTC timestamp for audit fields."""

    return datetime.now(UTC)


class Base(DeclarativeBase):
    """SQLAlchemy declarative base."""


class DailyReview(Base):
    """One logical daily review and pointers to its immutable versions."""

    __tablename__ = "daily_reviews"
    __table_args__ = (Index("ix_daily_reviews_status_date", "status", "review_date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    review_date: Mapped[date] = mapped_column(Date, unique=True, index=True)
    status: Mapped[str] = mapped_column(String(32), default="pending_review", index=True)
    title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    is_mock: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    latest_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    published_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    data_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    facts: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    metadata_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    versions: Mapped[list[DailyReviewVersion]] = relationship(
        back_populates="review",
        cascade="all, delete-orphan",
        order_by="DailyReviewVersion.version",
    )


class DailyReviewVersion(Base):
    """Immutable render snapshot for a specific version of a daily review."""

    __tablename__ = "daily_review_versions"
    __table_args__ = (
        UniqueConstraint("review_id", "version", name="uq_daily_review_version"),
        Index("ix_daily_review_versions_status", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    review_id: Mapped[int] = mapped_column(
        ForeignKey("daily_reviews.id", ondelete="RESTRICT"), index=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending_review", nullable=False)
    report_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    report_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    deterministic_report_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    llm_report_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    facts_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    validation_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    charts_snapshot: Mapped[dict[str, Any] | list[Any] | None] = mapped_column(JSON, nullable=True)
    assets_snapshot: Mapped[dict[str, Any] | list[Any] | None] = mapped_column(JSON, nullable=True)
    source_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    editor_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    review: Mapped[DailyReview] = relationship(back_populates="versions")


class JobRun(Base):
    """Operational job status, deliberately free of raw request payloads."""

    __tablename__ = "job_runs"
    __table_args__ = (
        Index("ix_job_runs_review_date_created", "review_date", "created_at"),
        Index("ix_job_runs_status", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    review_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    stage: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="queued", nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    elapsed_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_type: Mapped[str | None] = mapped_column(String(256), nullable=True)
    data_quality: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )


class NewsItemRecord(Base):
    """A durable, attributed news/announcement item captured for a review date.

    Only source-provided, attribution-preserving fields are stored (title, source, URL,
    time) plus the subsystem's scores.  Article bodies are never persisted here.
    """

    __tablename__ = "news_items"
    __table_args__ = (
        UniqueConstraint("review_date", "news_id", name="uq_news_item_review_news"),
        Index("ix_news_items_review_date", "review_date"),
        Index("ix_news_items_provider", "provider"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    news_id: Mapped[str] = mapped_column(String(64), index=True)
    review_date: Mapped[date] = mapped_column(Date)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    source: Mapped[str] = mapped_column(String(256), nullable=False)
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    region: Mapped[str | None] = mapped_column(String(32), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    credibility_score: Mapped[float] = mapped_column(Numeric(6, 4), default=0, nullable=False)
    importance_score: Mapped[float] = mapped_column(Numeric(6, 4), default=0, nullable=False)
    relevance_score: Mapped[float] = mapped_column(Numeric(6, 4), default=0, nullable=False)
    causal_confidence: Mapped[str] = mapped_column(String(16), default="none", nullable=False)
    is_mock: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )


class NewsFetchJobRecord(Base):
    """One news-collection checkpoint's audit row: counts and validity, never bodies."""

    __tablename__ = "news_fetch_jobs"
    __table_args__ = (Index("ix_news_fetch_jobs_review_date", "review_date", "collected_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    review_date: Mapped[date] = mapped_column(Date)
    collected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    provider: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="completed", nullable=False)
    fetched_items: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    retained_items: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_valid: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    provenance: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )


def database_url_from_environment() -> str:
    """Return a safe development default when no external database is configured."""

    return os.getenv("DATABASE_URL", "sqlite:///./data/market_review.db")


def _prepare_sqlite_directory(database_url: str) -> None:
    """Create only the parent of a configured SQLite database file if needed."""

    if not database_url.startswith("sqlite") or ":memory:" in database_url:
        return
    if "///" not in database_url:
        return
    filename = database_url.split("///", maxsplit=1)[1].split("?", maxsplit=1)[0]
    if not filename or filename.startswith("file:"):
        return
    Path(filename).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)


def _sqlite_connection_options(database_url: str) -> dict[str, Any]:
    if not database_url.startswith("sqlite"):
        return {}
    options: dict[str, Any] = {"connect_args": {"check_same_thread": False}}
    if ":memory:" in database_url:
        options["poolclass"] = StaticPool
    return options


def create_db_engine(database_url: str | None = None, *, echo: bool = False) -> Engine:
    """Create an engine suitable for SQLite development and PostgreSQL production."""

    resolved_url = database_url or database_url_from_environment()
    _prepare_sqlite_directory(resolved_url)
    options = _sqlite_connection_options(resolved_url)
    engine = create_engine(
        resolved_url,
        echo=echo,
        future=True,
        pool_pre_ping=not resolved_url.startswith("sqlite"),
        **options,
    )
    if resolved_url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _enable_sqlite_integrity(dbapi_connection: Any, _connection_record: Any) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=5000")
            finally:
                cursor.close()

    return engine


class Database:
    """Small unit-of-work wrapper used by both FastAPI and command-line jobs."""

    def __init__(self, database_url: str | None = None, *, echo: bool = False) -> None:
        self.url = database_url or database_url_from_environment()
        self.engine = create_db_engine(self.url, echo=echo)
        self.session_factory = sessionmaker(
            bind=self.engine, autoflush=False, expire_on_commit=False
        )

    def create_all(self) -> None:
        Base.metadata.create_all(self.engine)

    def dispose(self) -> None:
        self.engine.dispose()

    @contextmanager
    def session(self) -> Iterator[Session]:
        session = self.session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


_default_database: Database | None = None


def get_database(database_url: str | None = None) -> Database:
    """Get a process-local database for simple scripts and backwards-compatible use."""

    global _default_database
    target_url = database_url or database_url_from_environment()
    if _default_database is None or _default_database.url != target_url:
        if _default_database is not None:
            _default_database.dispose()
        _default_database = Database(target_url)
    return _default_database


def init_db(database_url: str | None = None) -> Database:
    """Initialise schema and return the database unit of work."""

    database = get_database(database_url)
    database.create_all()
    return database


__all__ = [
    "Base",
    "DailyReview",
    "DailyReviewVersion",
    "Database",
    "JobRun",
    "create_db_engine",
    "database_url_from_environment",
    "get_database",
    "init_db",
    "utc_now",
]
