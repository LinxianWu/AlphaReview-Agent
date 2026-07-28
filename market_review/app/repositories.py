# ruff: noqa: E501
"""Repositories for immutable review snapshots and lightweight operations data."""

from __future__ import annotations

import copy
import os
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, is_dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from math import ceil
from typing import Any, cast
from uuid import uuid4

from sqlalchemy import String, func, or_, select
from sqlalchemy.orm import Session, selectinload

from .db import (
    DailyReview,
    DailyReviewVersion,
    JobRun,
    NewsFetchJobRecord,
    NewsItemRecord,
    utc_now,
)

REVIEW_STATUSES = frozenset(
    {
        "generating",
        "deterministic_ready",
        "llm_generating",
        "validation_failed",
        "pending_review",
        "published",
        "withdrawn",
        "failed",
    }
)

_SENSITIVE_KEY_PARTS = (
    "password",
    "passwd",
    "api_key",
    "token",
    "authorization",
    "cookie",
    "secret",
    "credential",
    "access_token",
)
_SENSITIVE_ENV_NAMES = ("IFIND_USERNAME", "IFIND_PASSWORD", "DEEPSEEK_API_KEY", "ADMIN_TOKEN")


def _is_sensitive_snapshot_key(key: object) -> bool:
    """Keep numeric LLM usage counters while still redacting credential-bearing keys."""

    normalized = str(key).strip().lower().replace("-", "_")
    # Input/output token counters are accounting metrics, not API credentials.
    # A broad substring rule must not redact them before integer conversion.
    if normalized.endswith("_tokens"):
        return False
    return any(part in normalized for part in _SENSITIVE_KEY_PARTS)
_INLINE_SECRET = re.compile(
    r"(?i)\b(password|passwd|api[_-]?key|access[_-]?token|authorization|cookie|secret)\b\s*([:=])\s*[^\s,;]+"
)


class RepositoryError(RuntimeError):
    """Base repository exception suitable for a safe client-facing message."""


class ReviewNotFoundError(RepositoryError):
    """Requested review or version does not exist."""


class ReviewStateError(RepositoryError):
    """The requested lifecycle transition is not safe."""


@dataclass(frozen=True)
class ReviewRecord:
    review: DailyReview
    version: DailyReviewVersion


@dataclass(frozen=True)
class Page:
    items: list[DailyReview]
    page: int
    page_size: int
    total: int

    @property
    def total_pages(self) -> int:
        return max(1, ceil(self.total / self.page_size)) if self.page_size else 1


def parse_review_date(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError as exc:
        raise ValueError("review_date must be an ISO date") from exc


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _configured_secret_values() -> tuple[str, ...]:
    return tuple(value for name in _SENSITIVE_ENV_NAMES if (value := os.getenv(name)))


def _scrub_string(value: str) -> str:
    redacted = value
    for secret_value in _configured_secret_values():
        redacted = redacted.replace(secret_value, "[REDACTED]")
    return _INLINE_SECRET.sub(lambda match: f"{match.group(1)}{match.group(2)}[REDACTED]", redacted)


def json_snapshot(value: Any) -> Any:
    """Convert common domain objects to safe JSON-compatible snapshot values.

    The repository is a final boundary before durable storage.  It removes
    fields whose names suggest credentials and avoids persisting values of
    configured credentials if a provider accidentally included one in a body.
    """

    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Enum):
        return json_snapshot(value.value)
    if hasattr(value, "model_dump"):
        return json_snapshot(value.model_dump(mode="json"))
    if is_dataclass(value) and not isinstance(value, type):
        return json_snapshot(asdict(cast(Any, value)))
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if _is_sensitive_snapshot_key(key_text):
                result[key_text] = "[REDACTED]"
            else:
                result[key_text] = json_snapshot(item)
        return result
    if isinstance(value, (list, tuple, set)):
        return [json_snapshot(item) for item in value]
    if isinstance(value, str):
        return _scrub_string(value)
    return _scrub_string(str(value))


def _mapping(value: Any) -> dict[str, Any]:
    safe = json_snapshot(value)
    return safe if isinstance(safe, dict) else {}


def _snapshot_value(snapshot: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in snapshot:
            return snapshot[name]
    return None


def _report_title(report: Mapping[str, Any] | None) -> str | None:
    if not report:
        return None
    for key in ("title", "headline", "name"):
        value = report.get(key)
        if value:
            return _scrub_string(str(value))[:500]
    return None


def _normalise_status(value: Any, *, allow_published: bool = False) -> str:
    status = str(value or "pending_review").strip().lower()
    if status not in REVIEW_STATUSES:
        return "pending_review"
    if status == "published" and not allow_published:
        return "pending_review"
    return status


class ReviewRepository:
    """Persist generated reviews while preserving already published snapshots."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def _review(self, review_date: date, *, load_versions: bool = False) -> DailyReview | None:
        statement = select(DailyReview).where(DailyReview.review_date == review_date)
        if load_versions:
            statement = statement.options(selectinload(DailyReview.versions))
        return self.session.scalar(statement)

    def _version(self, review: DailyReview, version: int | None = None) -> DailyReviewVersion:
        selected_version = version
        if selected_version is None:
            selected_version = review.latest_version
        record = self.session.scalar(
            select(DailyReviewVersion).where(
                DailyReviewVersion.review_id == review.id,
                DailyReviewVersion.version == selected_version,
            )
        )
        if record is None:
            raise ReviewNotFoundError("Review version was not found")
        return record

    def get(
        self, review_date: date | datetime | str, *, version: int | None = None
    ) -> ReviewRecord:
        parsed_date = parse_review_date(review_date)
        review = self._review(parsed_date)
        if review is None:
            raise ReviewNotFoundError("Review was not found")
        return ReviewRecord(review=review, version=self._version(review, version))

    def get_published(self, review_date: date | datetime | str) -> ReviewRecord:
        parsed_date = parse_review_date(review_date)
        review = self._review(parsed_date)
        if review is None or review.published_version is None:
            raise ReviewNotFoundError("Published review was not found")
        return ReviewRecord(review=review, version=self._version(review, review.published_version))

    def latest_published(self) -> ReviewRecord | None:
        review = self.session.scalar(
            select(DailyReview)
            .where(DailyReview.published_version.is_not(None))
            .order_by(DailyReview.review_date.desc())
            .limit(1)
        )
        return (
            None
            if review is None
            else ReviewRecord(
                review=review, version=self._version(review, review.published_version)
            )
        )

    def latest(self) -> ReviewRecord | None:
        review = self.session.scalar(
            select(DailyReview).order_by(DailyReview.review_date.desc()).limit(1)
        )
        return (
            None if review is None else ReviewRecord(review=review, version=self._version(review))
        )

    def list(
        self,
        *,
        review_date: date | datetime | str | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        page_size: int = 20,
        published_only: bool = False,
    ) -> Page:
        page = max(1, page)
        page_size = min(max(1, page_size), 100)
        filters: list[Any] = []
        if review_date:
            filters.append(DailyReview.review_date == parse_review_date(review_date))
        if published_only:
            filters.append(DailyReview.published_version.is_not(None))
        if status and status != "all":
            filters.append(DailyReview.status == _normalise_status(status, allow_published=True))
        if keyword:
            term = f"%{str(keyword).strip()}%"
            filters.append(
                or_(DailyReview.title.ilike(term), DailyReview.review_date.cast(String).ilike(term))
            )

        statement = select(DailyReview).where(*filters).order_by(DailyReview.review_date.desc())
        total = int(
            self.session.scalar(select(func.count()).select_from(statement.subquery())) or 0
        )
        items = list(
            self.session.scalars(statement.offset((page - 1) * page_size).limit(page_size))
        )
        return Page(items=items, page=page, page_size=page_size, total=total)

    def save_generated_snapshot(
        self,
        snapshot: Mapping[str, Any] | Any,
        *,
        create_new_version: bool = False,
    ) -> ReviewRecord:
        """Save a pipeline snapshot and honour its explicit publication status.

        Re-runs update an unfinished draft in place for idempotence. Once a
        version has been published or withdrawn, a fresh version is created.
        """

        safe_snapshot = _mapping(snapshot)
        raw_date = _snapshot_value(safe_snapshot, "review_date", "date", "trade_date")
        if raw_date is None:
            raise ValueError("snapshot must include review_date")
        review_date = parse_review_date(raw_date)
        report = _mapping(
            _snapshot_value(safe_snapshot, "report", "generated_report", "report_json")
        )
        facts = _mapping(_snapshot_value(safe_snapshot, "facts", "facts_snapshot"))
        validation = _mapping(_snapshot_value(safe_snapshot, "validation", "validation_report"))
        deterministic = _mapping(_snapshot_value(safe_snapshot, "deterministic_report"))
        llm_report = _mapping(_snapshot_value(safe_snapshot, "llm_report", "deepseek_report"))
        charts = json_snapshot(_snapshot_value(safe_snapshot, "charts", "charts_snapshot"))
        assets = json_snapshot(
            _snapshot_value(safe_snapshot, "assets", "exports", "asset_snapshot")
        )
        source_snapshot = _mapping(
            {
                "data_quality": _snapshot_value(safe_snapshot, "data_quality"),
                "job": _snapshot_value(safe_snapshot, "job", "job_metadata"),
                "usage": _snapshot_value(safe_snapshot, "usage"),
                "data_updated_at": _snapshot_value(safe_snapshot, "data_updated_at", "updated_at"),
                "is_mock": _snapshot_value(safe_snapshot, "is_mock", "mock_mode"),
            }
        )
        requested_status = _normalise_status(
            _snapshot_value(safe_snapshot, "status"), allow_published=True
        )
        review = self._review(review_date)

        if review is None:
            review = DailyReview(review_date=review_date, status=requested_status, latest_version=1)
            self.session.add(review)
            self.session.flush()
            version = DailyReviewVersion(review_id=review.id, version=1, status=requested_status)
            self.session.add(version)
        else:
            version = self._version(review)
            if create_new_version or version.status in {"published", "withdrawn"}:
                version = self._copy_version(review, version)
            version.status = requested_status

        version.report_json = report or None
        version.report_text = self._report_text(report)
        version.deterministic_report_json = deterministic or None
        version.llm_report_json = llm_report or None
        version.facts_snapshot = facts or None
        version.validation_snapshot = validation or None
        version.charts_snapshot = charts if isinstance(charts, (dict, list)) else None
        version.assets_snapshot = assets if isinstance(assets, (dict, list)) else None
        version.source_snapshot = source_snapshot
        if requested_status == "published":
            version.published_at = utc_now()
            review.published_version = version.version
        review.status = version.status
        review.title = _report_title(report) or review.title
        review.facts = facts or review.facts
        review.is_mock = bool(
            safe_snapshot.get("is_mock", safe_snapshot.get("mock_mode", review.is_mock))
        )
        review.data_updated_at = (
            _parse_datetime(source_snapshot.get("data_updated_at")) or review.data_updated_at
        )
        review.metadata_snapshot = source_snapshot
        review.latest_version = version.version
        self.session.flush()
        return ReviewRecord(review=review, version=version)

    @staticmethod
    def _report_text(report: Mapping[str, Any]) -> str | None:
        if not report:
            return None
        paragraphs: list[str] = []
        for item in report.get("executive_summary", []) or []:
            if item:
                paragraphs.append(str(item))
        for section in report.get("sections", []) or []:
            if isinstance(section, Mapping):
                heading = section.get("heading") or section.get("title")
                if heading:
                    paragraphs.append(str(heading))
                paragraphs.extend(
                    str(value) for value in section.get("paragraphs", []) or [] if value
                )
            elif section:
                paragraphs.append(str(section))
        return "\n\n".join(paragraphs) or None

    def _copy_version(self, review: DailyReview, source: DailyReviewVersion) -> DailyReviewVersion:
        new_version = DailyReviewVersion(
            review_id=review.id,
            version=review.latest_version + 1,
            status="pending_review",
            report_json=copy.deepcopy(source.report_json),
            report_text=source.report_text,
            deterministic_report_json=copy.deepcopy(source.deterministic_report_json),
            llm_report_json=copy.deepcopy(source.llm_report_json),
            facts_snapshot=copy.deepcopy(source.facts_snapshot),
            validation_snapshot=copy.deepcopy(source.validation_snapshot),
            charts_snapshot=copy.deepcopy(source.charts_snapshot),
            assets_snapshot=copy.deepcopy(source.assets_snapshot),
            source_snapshot=copy.deepcopy(source.source_snapshot),
        )
        self.session.add(new_version)
        review.latest_version = new_version.version
        review.status = "pending_review"
        self.session.flush()
        return new_version

    def create_new_version(
        self, review_date: date | datetime | str, *, from_version: int | None = None
    ) -> ReviewRecord:
        review = self._review(parse_review_date(review_date))
        if review is None:
            raise ReviewNotFoundError("Review was not found")
        source = self._version(review, from_version)
        return ReviewRecord(review=review, version=self._copy_version(review, source))

    def update_draft_text(
        self,
        review_date: date | datetime | str,
        report_text: str,
        *,
        version: int | None = None,
        editor_note: str | None = None,
    ) -> ReviewRecord:
        record = self.get(review_date, version=version)
        if record.version.status in {"published", "withdrawn"}:
            raise ReviewStateError("Published versions are immutable; create a new version first")
        text = _scrub_string(report_text.strip())
        title = record.review.title or f"{record.review.review_date.isoformat()} 市场复盘"
        record.version.report_text = text
        record.version.report_json = {
            "title": title,
            "sections": [
                {"section_key": "edited", "heading": "编辑稿", "paragraphs": text.splitlines()}
            ],
        }
        record.version.editor_note = _scrub_string(editor_note) if editor_note else None
        record.version.status = "pending_review"
        record.review.status = "pending_review"
        record.review.latest_version = record.version.version
        self.session.flush()
        return record

    def publish(
        self, review_date: date | datetime | str, *, version: int | None = None
    ) -> ReviewRecord:
        record = self.get(review_date, version=version)
        validation_status = str(
            (record.version.validation_snapshot or {}).get("status", "")
        ).lower()
        if validation_status == "failed":
            raise ReviewStateError("A failed validation report blocks publication")
        if record.version.status in {"withdrawn", "failed", "validation_failed"}:
            raise ReviewStateError("This version cannot be published in its current state")
        record.version.status = "published"
        record.version.published_at = utc_now()
        record.review.published_version = record.version.version
        record.review.latest_version = max(record.review.latest_version, record.version.version)
        record.review.status = "published"
        self.session.flush()
        return record

    def withdraw(
        self, review_date: date | datetime | str, *, version: int | None = None
    ) -> ReviewRecord:
        record = self.get(review_date, version=version)
        if record.version.status != "published":
            raise ReviewStateError("Only a published version can be withdrawn")
        record.version.status = "withdrawn"
        record.version.withdrawn_at = utc_now()
        fallback = self.session.scalar(
            select(DailyReviewVersion)
            .where(
                DailyReviewVersion.review_id == record.review.id,
                DailyReviewVersion.status == "published",
            )
            .order_by(DailyReviewVersion.version.desc())
            .limit(1)
        )
        if fallback:
            record.review.published_version = fallback.version
            record.review.status = "published"
        else:
            record.review.published_version = None
            record.review.status = "withdrawn"
        self.session.flush()
        return record


class JobRepository:
    """Store display-safe job summaries used by the operations page."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def upsert(self, payload: Mapping[str, Any] | Any) -> JobRun:
        safe = _mapping(payload)
        job_id = str(safe.get("job_id") or uuid4())
        job = self.session.scalar(select(JobRun).where(JobRun.job_id == job_id))
        if job is None:
            job = JobRun(job_id=job_id)
            self.session.add(job)
        raw_date = safe.get("review_date") or safe.get("target_date")
        job.review_date = parse_review_date(raw_date) if raw_date else job.review_date
        job.stage = str(safe.get("stage") or job.stage or "queued")[:128]
        job.status = str(safe.get("status") or job.status or "queued")[:32]
        job.started_at = _parse_datetime(safe.get("started_at")) or job.started_at
        job.completed_at = _parse_datetime(safe.get("completed_at")) or job.completed_at
        job.elapsed_ms = (
            int(safe["elapsed_ms"]) if safe.get("elapsed_ms") is not None else job.elapsed_ms
        )
        job.retry_count = int(safe.get("retry_count", job.retry_count or 0))
        job.error_type = str(safe["error_type"])[:256] if safe.get("error_type") else None
        job.data_quality = _mapping(safe.get("data_quality")) or None
        job.details = _mapping(safe.get("details") or safe.get("metadata")) or None
        self.session.flush()
        return job

    def queue_regeneration(self, review_date: date | datetime | str) -> JobRun:
        return self.upsert(
            {
                "job_id": f"regenerate-{parse_review_date(review_date).isoformat()}-{uuid4().hex[:10]}",
                "review_date": parse_review_date(review_date),
                "stage": "report_regeneration",
                "status": "queued",
            }
        )

    def recent(self, *, limit: int = 30) -> list[JobRun]:
        return list(
            self.session.scalars(
                select(JobRun).order_by(JobRun.created_at.desc()).limit(max(1, min(limit, 100)))
            )
        )


def _coerce_float(value: Any) -> float:
    """Best-effort float for persisted scores; unparseable/missing becomes 0.0."""

    if value is None or isinstance(value, bool):
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


class NewsRepository:
    """Persist attributed news items and per-checkpoint fetch audits (no article bodies)."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def record_snapshot(
        self,
        review_date: date | datetime | str,
        items: Any,
        *,
        provenance: Mapping[str, Any] | None = None,
        quality: Mapping[str, Any] | None = None,
        collected_at: Any = None,
    ) -> NewsFetchJobRecord:
        review_day = parse_review_date(review_date)
        prov = _mapping(provenance)
        qual = _mapping(quality)
        rows = list(items) if isinstance(items, (list, tuple)) else []
        job = NewsFetchJobRecord(
            review_date=review_day,
            collected_at=_parse_datetime(collected_at) or utc_now(),
            provider=(str(prov.get("provider"))[:128] if prov.get("provider") else None),
            status=str(prov.get("status") or "completed")[:32],
            fetched_items=int(prov.get("fetched_items") or 0),
            retained_items=len(rows),
            is_valid=bool(qual.get("is_valid", True)),
            provenance=prov or None,
        )
        self.session.add(job)
        for raw in rows:
            item = _mapping(raw)
            news_id = str(item.get("id") or item.get("item_id") or "").strip()
            url = str(item.get("url") or item.get("source_url") or "").strip()
            if not news_id or not url:
                continue
            existing = self.session.scalar(
                select(NewsItemRecord).where(
                    NewsItemRecord.review_date == review_day,
                    NewsItemRecord.news_id == news_id,
                )
            )
            record = existing or NewsItemRecord(news_id=news_id, review_date=review_day)
            record.provider = str(item.get("provider") or "")[:64]
            record.source = str(item.get("source") or "")[:256]
            record.source_type = str(item.get("source_type") or "rss")[:32]
            record.title = str(item.get("title") or "")
            record.summary = str(item.get("summary") or "") or None
            record.url = url
            record.category = (str(item.get("category"))[:64] if item.get("category") else None)
            record.region = (str(item.get("region"))[:32] if item.get("region") else None)
            record.published_at = _parse_datetime(item.get("published_at"))
            record.credibility_score = _coerce_float(item.get("credibility_score"))
            record.importance_score = _coerce_float(item.get("importance_score"))
            record.relevance_score = _coerce_float(item.get("relevance_score"))
            record.causal_confidence = str(item.get("causal_confidence") or "none")[:16]
            record.is_mock = bool(item.get("is_mock"))
            if existing is None:
                self.session.add(record)
        self.session.flush()
        return job

    def items_for(
        self, review_date: date | datetime | str, *, limit: int = 200
    ) -> list[NewsItemRecord]:
        review_day = parse_review_date(review_date)
        return list(
            self.session.scalars(
                select(NewsItemRecord)
                .where(NewsItemRecord.review_date == review_day)
                .order_by(NewsItemRecord.importance_score.desc(), NewsItemRecord.news_id)
                .limit(max(1, min(limit, 500)))
            )
        )

    def recent_jobs(self, *, limit: int = 30) -> list[NewsFetchJobRecord]:
        return list(
            self.session.scalars(
                select(NewsFetchJobRecord)
                .order_by(NewsFetchJobRecord.collected_at.desc())
                .limit(max(1, min(limit, 100)))
            )
        )




__all__ = [
    "JobRepository",
    "NewsRepository",
    "Page",
    "REVIEW_STATUSES",
    "RepositoryError",
    "ReviewNotFoundError",
    "ReviewRecord",
    "ReviewRepository",
    "ReviewStateError",
    "json_snapshot",
    "parse_review_date",
]
