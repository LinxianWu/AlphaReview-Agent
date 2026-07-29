"""Idempotent, review-first orchestration for the daily market pipeline.

This module intentionally keeps iFind collection separate from the FastAPI
process.  Real mode logs into the configured iFind SDK directly, while mock
mode is fully local and produces the same dated snapshot contract.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import asdict, dataclass, is_dataclass
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from typing import Any, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

import pandas as pd

from .config import Settings, get_settings
from .db import Database
from .exceptions import DataValidationError, IFindEmptyDataError
from .providers.llm import build_llm_provider
from .providers.mock import MockProvider
from .repositories import (
    JobRepository,
    NewsRepository,
    ReviewNotFoundError,
    ReviewRepository,
)
from .services.charts import ChartService
from .services.data_quality import DataQualityService
from .services.documents import DocumentExportService
from .services.facts import FactSnapshotService
from .services.news import NewsService
from .services.ranking import RankingService
from .services.reporting import ReportService
from .services.technical import TechnicalAnalysisService
from .services.validation import ValidationService

logger = logging.getLogger("market_review.pipeline")

OHLCV_INDICATORS = ["open", "high", "low", "close", "pre_close", "volume", "amount"]
CORE_INSTRUMENTS = (
    "000001.SH",
    "399001.SZ",
    "399006.SZ",
    "000688.SH",
    "000300.SH",
    "SPX.GI",
    "DJI.GI",
    "NDX.GI",
    "SOX.GI",
    "HSTECH.HI",
    "AU.SHF",
    "TL.CFE",
)
# Every report must include the domestic benchmark K-lines shown in the market
# snapshot.  Sector charts are then appended for the three strongest and three
# weakest directions, giving the web report and document exports the same,
# complete chart universe.
DOMESTIC_CHART_INSTRUMENTS = (
    "000001.SH",
    "000300.SH",
    "000688.SH",
    "399001.SZ",
    "399006.SZ",
)
# A-share closing reviews are prepared before the same-day US close. Use the
# latest completed US session as an explicit cross-market reference.
OVERNIGHT_OVERSEAS_INSTRUMENTS = (
    "SPX.GI",
    "DJI.GI",
    "NDX.GI",
    "SOX.GI",
)
# Hong Kong has its own same-day closing session. Keep it distinct from the
# preceding US session so the report and K-line title disclose the correct date.
SAME_DAY_OVERSEAS_INSTRUMENTS = (
    "HSTECH.HI",
)
OVERSEAS_MARKET_INSTRUMENTS = (
    *OVERNIGHT_OVERSEAS_INSTRUMENTS,
    *SAME_DAY_OVERSEAS_INSTRUMENTS,
)

CHART_DISPLAY_NAMES = {
    "000001.SH": "上证指数",
    "000300.SH": "沪深300",
    "000688.SH": "科创50",
    "399001.SZ": "深证成指",
    "399006.SZ": "创业板指",
    "SPX.GI": "标普500",
    "DJI.GI": "道琼斯工业平均",
    "NDX.GI": "纳斯达克100",
    "SOX.GI": "费城半导体指数",
    "HSTECH.HI": "恒生科技指数",
    "AU.SHF": "沪金主力",
    "TL.CFE": "30年期国债期货",
}
SENSITIVE_PARTS = (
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


def _as_date(value: date | datetime | str | None) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value:
        return date.fromisoformat(str(value)[:10])
    return datetime.now(UTC).date()


def _concat_non_empty_frames(frames: list[pd.DataFrame]) -> pd.DataFrame:
    """Concatenate actual observations without carrying all-NA placeholder columns."""

    prepared: list[pd.DataFrame] = []
    for frame in frames:
        if frame.empty:
            continue
        cleaned = frame.dropna(axis=1, how="all")
        prepared.append(cleaned if len(cleaned.columns) else frame)
    return pd.concat(prepared, ignore_index=True) if prepared else pd.DataFrame()


def _missing_ohlc_codes(
    frame: pd.DataFrame,
    expected_codes: Sequence[str],
    *,
    as_of: date | None = None,
) -> list[str]:
    """Return requested symbols without a complete (and optionally current) OHLC row.

    Overseas vendors occasionally return a stale historical row even when the caller
    requested a single completed session.  A stale row must not be treated as a
    current overseas close or used to draw a current K-line, so callers can require
    a row exactly on ``as_of``.
    """

    if frame.empty or "code" not in frame.columns:
        return list(expected_codes)
    missing: list[str] = []
    for code in expected_codes:
        rows = frame.loc[frame["code"].astype(str) == code].copy()
        if rows.empty or any(column not in rows.columns for column in ("open", "high", "low", "close")):
            missing.append(code)
            continue
        if as_of is not None:
            if "date" not in rows.columns:
                missing.append(code)
                continue
            observed_dates = pd.to_datetime(rows["date"], errors="coerce").dt.date
            rows = rows.loc[observed_dates == as_of]
        if rows.empty or rows[["open", "high", "low", "close"]].dropna(how="any").empty:
            missing.append(code)
    return missing


def _rows_as_of(frame: pd.DataFrame, as_of: date) -> pd.DataFrame:
    """Keep only observations explicitly dated to a requested completed session."""

    if frame.empty or "date" not in frame.columns:
        return pd.DataFrame(columns=frame.columns)
    observed_dates = pd.to_datetime(frame["date"], errors="coerce").dt.date
    return frame.loc[observed_dates == as_of].copy()


def _records(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if isinstance(value, pd.DataFrame):
        return [dict(item) for item in value.to_dict(orient="records")]
    if hasattr(value, "to_dict"):
        try:
            output = value.to_dict(orient="records")
            if isinstance(output, list):
                return [dict(item) for item in output]
        except (TypeError, ValueError):
            pass
    if isinstance(value, Mapping):
        return [dict(value)]
    result: list[dict[str, Any]] = []
    for item in value:
        if isinstance(item, Mapping):
            result.append(dict(item))
        elif hasattr(item, "model_dump"):
            result.append(dict(item.model_dump(mode="json")))
        elif is_dataclass(item) and not isinstance(item, type):
            result.append(asdict(cast(Any, item)))
        else:
            result.append(dict(vars(item)))
    return result


def _safe_json(value: Any) -> Any:
    """Return a durable redacted JSON representation at a final storage boundary."""
    if hasattr(value, "to_dict"):
        try:
            value = value.to_dict()
        except TypeError:
            pass
    elif hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    elif is_dataclass(value) and not isinstance(value, type):
        value = asdict(cast(Any, value))
    if isinstance(value, Mapping):
        return {
            str(key): "[REDACTED]"
            if any(part in str(key).lower() for part in SENSITIVE_PARTS)
            else _safe_json(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set)):
        return [_safe_json(item) for item in value]
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


class FileRunLock:
    """A conservative cross-platform local lock for one dated pipeline run.

    Redis can be injected by deployment orchestration; this implementation is
    deliberately a local development fallback rather than a claim of a
    distributed lock.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._held = False

    def __enter__(self) -> FileRunLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            raise RuntimeError(f"Daily job lock is already held: {self.path.name}") from exc
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(
                json.dumps({"pid": os.getpid(), "created_at": datetime.now(UTC).isoformat()})
            )
        self._held = True
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        if self._held:
            try:
                self.path.unlink(missing_ok=True)
            finally:
                self._held = False


@dataclass(frozen=True)
class PipelineResult:
    job_id: str
    review_date: date
    status: str
    is_mock: bool
    facts_version: str
    report_version: str
    output_dir: Path
    assets: dict[str, Any]
    data_quality: dict[str, Any]
    validation: dict[str, Any]
    reused: bool = False
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "review_date": self.review_date.isoformat(),
            "status": self.status,
            "is_mock": self.is_mock,
            "facts_version": self.facts_version,
            "report_version": self.report_version,
            "output_dir": str(self.output_dir),
            "assets": _safe_json(self.assets),
            "data_quality": _safe_json(self.data_quality),
            "validation": _safe_json(self.validation),
            "reused": self.reused,
            "message": self.message,
        }


class DailyReviewPipeline:
    """Build immutable daily snapshots from a provider without auto-publishing."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        database: Database | None = None,
        market_provider: Any | None = None,
        llm_provider: Any | None = None,
        news_provider: Any | None = None,
        root_dir: str | Path = ".",
    ) -> None:
        self.settings = settings or get_settings()
        self.root_dir = Path(root_dir).resolve()
        self.data_dir = self.root_dir / "data"
        self.database = database or Database(self.settings.database_url)
        self._market_provider = market_provider
        self._llm_provider = llm_provider
        self._news_provider = news_provider
        self.quality = DataQualityService()
        self.ranking = RankingService()
        self.technicals = TechnicalAnalysisService()
        self.news = NewsService()
        self.facts_service = FactSnapshotService()
        self.reports = ReportService()
        self.charts = ChartService()
        self.documents = DocumentExportService()
        self.validator = ValidationService()

    def _provider(self, review_date: date, mock: bool | None) -> Any:
        if self._market_provider is not None:
            return self._market_provider
        use_mock = self.settings.mock_mode if mock is None else mock
        if use_mock:
            return MockProvider(as_of_date=review_date)
        # Import lazily so the web process and Mock mode do not require iFinDAPI.
        from .providers.ifind_sdk import IFindClient

        # Opt in to the verified 问财/数据池 sector discovery; without this the client
        # stays fail-closed on ``get_sector_universe``.
        return IFindClient(self.settings).use_ifind_universe()

    def _llm(self, mock: bool) -> Any:
        if self._llm_provider is not None:
            return self._llm_provider
        if mock:
            from .providers.llm import MockLlmProvider

            return MockLlmProvider()
        return build_llm_provider(self.settings)

    def _news_collector(self) -> Any:
        if self._news_provider is not None:
            return self._news_provider
        from .providers.news_rss import RssNewsProvider, load_rss_feed_sources

        source_path = Path(self.settings.news_sources_path)
        if not source_path.is_absolute():
            source_path = self.root_dir / source_path
        return RssNewsProvider(
            load_rss_feed_sources(source_path),
            timeout_seconds=self.settings.news_timeout_seconds,
            max_retries=self.settings.news_max_retries,
            summary_max_chars=self.settings.news_summary_max_chars,
            # A temporary outage of one public source must not erase attributed
            # items returned by the other configured sources.  The per-source
            # failures remain visible in provenance and data-quality output.
            allow_partial_sources=True,
        )

    def _collect_real_news(
        self, trade_date: date, selected_sectors: list[dict[str, Any]]
    ) -> tuple[list[Any], list[Any], dict[str, Any], dict[str, Any]]:
        """Collect attributed news via the subsystem (fetch -> dedup -> score -> match).

        The verified metadata-only RSS provider stays the fetcher; its output is routed
        through :class:`NewsCollectionService` for three-layer dedup, credibility/importance
        scoring, and sector matching.  A failed fetch is never dressed up as an empty-news
        day: an all-source outage yields ``is_valid=False`` for human review.
        """
        from .news import NewsCollectionService, RssNewsProviderAdapter, build_keyword_set

        local_timezone = ZoneInfo(self.settings.app_timezone)
        window_start = datetime.combine(
            trade_date - timedelta(days=self.settings.news_lookback_days),
            time.min,
            tzinfo=local_timezone,
        )
        window_end = datetime.combine(trade_date, time.max, tzinfo=local_timezone)
        keyword_sets = [
            build_keyword_set(
                code=str(sector.get("code")),
                name=str(sector.get("name") or sector.get("code") or ""),
            )
            for sector in selected_sectors
            if sector.get("code")
        ]

        collector: Any | None = None
        source_count: int | None = None
        try:
            collector = self._news_collector()
            configured_count = getattr(collector, "source_count", None)
            source_count = int(configured_count) if configured_count is not None else None
            service = NewsCollectionService(max_items=self.settings.news_max_items)
            result = service.collect(
                [RssNewsProviderAdapter(collector)],
                keyword_sets,
                window_start=window_start,
                window_end=window_end,
            )
        except Exception as exc:  # Defensive: news must never crash the market review.
            logger.warning(
                "news_collection_failed",
                extra={"error_type": type(exc).__name__, "review_date": trade_date.isoformat()},
            )
            quality = {
                "dataset": "news",
                "checked_rows": 0,
                "valid_rows": 0,
                "is_valid": False,
                "issues": [
                    {
                        "code": "news_collection_failed",
                        "severity": "error",
                        "message": "News collection failed for all configured sources",
                    }
                ],
            }
            provenance = {
                "provider": "news_subsystem",
                "status": "failed",
                "source_count": source_count,
                "failed_sources": self._rss_failures(collector),
                "window_start": window_start.astimezone(UTC).isoformat(),
                "window_end": window_end.astimezone(UTC).isoformat(),
                "fetched_items": 0,
                "retained_items": 0,
                "max_items": self.settings.news_max_items,
            }
            return [], [], quality, provenance

        feed_failures = self._rss_failures(collector)
        news_items = [self._facts_news_item(item) for item in result.items]
        news_matches = result.matches_as_dicts()

        quality = dict(result.quality)
        quality["dataset"] = "news"
        raw_issues = quality.get("issues")
        issues: list[dict[str, Any]] = (
            [dict(issue) for issue in raw_issues if isinstance(issue, Mapping)]
            if isinstance(raw_issues, list)
            else []
        )
        if source_count == 0 and not any(i.get("code") == "news_no_sources" for i in issues):
            quality["is_valid"] = False
            issues.append(
                {
                    "code": "news_no_sources",
                    "severity": "error",
                    "message": "No news sources are configured for a real review",
                }
            )
        elif (
            feed_failures
            and quality.get("is_valid")
            and not any(i.get("code") == "news_source_partial_failure" for i in issues)
        ):
            issues.append(
                {
                    "code": "news_source_partial_failure",
                    "severity": "warning",
                    "message": "One or more news sources failed; retained reachable-source metadata",
                }
            )
        quality["issues"] = issues

        status = (
            "no_sources"
            if source_count == 0
            else "failed"
            if not quality["is_valid"]
            else "partial_failure"
            if feed_failures
            else ("completed_empty" if not news_items else "completed")
        )
        provenance = dict(result.provenance)
        provenance["provider"] = "rss_atom+news_subsystem"
        provenance["status"] = status
        provenance["source_count"] = source_count
        provenance["failed_sources"] = feed_failures
        return news_items, news_matches, quality, provenance

    @staticmethod
    def _rss_failures(collector: Any) -> list[dict[str, Any]]:
        return [
            dict(item)
            for item in getattr(collector, "last_failures", ())
            if isinstance(item, Mapping)
        ]

    @staticmethod
    def _news_dict(item: Any) -> dict[str, Any]:
        """Normalise a news item/match (subsystem dict or legacy dataclass) to a dict."""

        raw = item.to_dict() if hasattr(item, "to_dict") else item
        return cast("dict[str, Any]", dict(raw))

    def collect_news(
        self, review_date: date, *, as_of: datetime | None = None
    ) -> dict[str, Any]:
        """Collect and persist a standalone intraday news snapshot (no market data).

        Used by the scheduler's multiple daily news checkpoints so attributed items are
        captured through the day; the authoritative review re-collects and sector-matches
        at publish time.  Each call writes a timestamped snapshot under ``data/news/{date}``
        without touching the review record, and never fabricates on failure.
        """

        stamp = as_of or datetime.now(ZoneInfo(self.settings.app_timezone))
        news_items, _matches, quality, provenance = self._collect_real_news(review_date, [])
        item_dicts = [self._news_dict(item) for item in news_items]
        news_dir = self._path("news", review_date)
        snapshot = {
            "review_date": review_date.isoformat(),
            "collected_at": stamp.isoformat(),
            "items": item_dicts,
            "quality": quality,
            "provenance": provenance,
        }
        self._atomic_json(news_dir / f"intraday_{stamp:%H%M}.json", snapshot)
        self._persist_news(review_date, item_dicts, provenance, quality, stamp)
        return {
            "review_date": review_date.isoformat(),
            "collected_at": stamp.isoformat(),
            "retained_items": len(news_items),
            "is_valid": bool(quality.get("is_valid")),
        }

    def _persist_news(
        self,
        review_date: date,
        items: list[dict[str, Any]],
        provenance: dict[str, Any],
        quality: dict[str, Any],
        collected_at: datetime | None = None,
    ) -> None:
        """Best-effort relational capture of the news snapshot; never blocks a review."""

        try:
            self.database.create_all()
            with self.database.session() as session:
                NewsRepository(session).record_snapshot(
                    review_date,
                    items,
                    provenance=provenance,
                    quality=quality,
                    collected_at=collected_at,
                )
        except Exception as exc:  # Persistence is auxiliary; the JSON snapshot is canonical.
            logger.warning("news_persist_failed", extra={"error_type": type(exc).__name__})


    @staticmethod
    def _facts_news_item(item: Any) -> dict[str, Any]:
        """Map a subsystem ``NewsItem`` to a facts dict.

        Keeps the legacy keys every downstream reader expects (``url``/``source``/
        ``title``/``published_at``/``summary``) while adding the richer attribution the
        news subsystem computes (source type, credibility/importance/relevance, causal
        confidence).  Extra keys are ignored by validation, so this is fully additive.
        """

        return {
            "title": item.title,
            "source": item.source,
            "published_at": item.published_at.isoformat(),
            "url": item.source_url,
            "summary": item.summary or "",
            "category": item.category,
            "region": item.region,
            "is_mock": item.provider == "mock",
            "item_id": item.id,
            "id": item.id,
            "provider": item.provider,
            "source_type": item.source_type,
            "source_url": item.source_url,
            "credibility_score": item.credibility_score,
            "importance_score": item.importance_score,
            "relevance_score": item.relevance_score,
            "causal_confidence": item.causal_confidence,
        }


    def _path(self, kind: str, review_date: date) -> Path:
        return self.data_dir / kind / review_date.isoformat()

    def _atomic_json(self, target: Path, payload: Any) -> Path:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_text(
            json.dumps(_safe_json(payload), ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        temporary.replace(target)
        return target

    def _atomic_parquet(self, target: Path, frame: pd.DataFrame) -> Path | None:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".tmp.parquet")
        try:
            frame.to_parquet(temporary, index=False)
            temporary.replace(target)
            return target
        except (ImportError, ModuleNotFoundError, ValueError) as exc:
            logger.warning("parquet_unavailable", extra={"error_type": type(exc).__name__})
            temporary.unlink(missing_ok=True)
            # A CSV companion retains the raw snapshot but carries an explicit suffix.
            csv_target = target.with_suffix(".csv")
            csv_temporary = csv_target.with_suffix(".csv.tmp")
            frame.to_csv(csv_temporary, index=False, encoding="utf-8")
            csv_temporary.replace(csv_target)
            return csv_target

    def _trading_day(self, provider: Any, desired: date) -> date:
        calendar = provider.get_trading_calendar(desired - timedelta(days=14), desired, "CN")
        eligible = [item for item in calendar if item <= desired]
        if not eligible:
            raise IFindEmptyDataError(
                f"No trading day is available on or before {desired.isoformat()}"
            )
        return _as_date(max(eligible))

    @staticmethod
    def _context(provider: Any) -> AbstractContextManager[Any]:
        if hasattr(provider, "__enter__") and hasattr(provider, "__exit__"):
            return cast(AbstractContextManager[Any], provider)
        return nullcontext(provider)

    @staticmethod
    def _latest_completed_overseas_session(
        provider: Any, review_date: date, *, include_review_date: bool = False
    ) -> date:
        """Return the latest verified US session for an A-share review.

        A report made after the A-share close must exclude the same-date US
        session because it has not closed yet.  A report made at 07:30 Beijing
        time on the following morning may safely include that session instead.
        The morning runner is invoked only after that same-date US session has
        closed.  In that mode request the review date directly instead of
        depending on a vendor calendar that may publish the new US session
        with a delay.  The subsequent quote request still enforces an exact
        date match and complete OHLC, so unavailable or holiday data is
        disclosed as missing rather than replaced with stale prices.

        Close-time runs remain calendar-driven and conservative because the
        same-date US session has not closed yet.
        """

        if include_review_date:
            return review_date

        fallback = review_date - timedelta(days=1)
        while fallback.weekday() >= 5:
            fallback -= timedelta(days=1)
        try:
            calendar_end = review_date - timedelta(days=1)
            calendar = provider.get_trading_calendar(
                review_date - timedelta(days=14), calendar_end, "US"
            )
        except Exception as exc:  # calendar metadata must never block an A-share report
            logger.info(
                "overseas_calendar_unavailable",
                extra={"review_date": review_date.isoformat(), "error_type": type(exc).__name__},
            )
            return fallback
        completed = [_as_date(item) for item in calendar if _as_date(item) < review_date]
        return max(completed) if completed else fallback

    def _llm_context(self, facts: Mapping[str, Any]) -> dict[str, Any]:
        """Return a compact, attributable fact subset for the paid model call.

        Full snapshots contain historical bars, raw provider payloads, and the
        complete sector ranking. They are useful for auditing but needlessly
        consume tokens. The LLM only receives the facts it may summarize.
        """

        def row_subset(row: Any, fields: tuple[str, ...]) -> dict[str, Any]:
            source = row if isinstance(row, Mapping) else {}
            return {field: source[field] for field in fields if source.get(field) is not None}

        market = [
            row_subset(item, ("code", "name", "close", "pct_change", "amount"))
            for item in facts.get("market", [])[:12]
            if isinstance(item, Mapping)
        ]
        ranking: Mapping[str, Any] = (
            cast(Mapping[str, Any], facts.get("ranking"))
            if isinstance(facts.get("ranking"), Mapping)
            else {}
        )
        sectors = [
            row_subset(item, ("code", "name", "change_pct", "amount"))
            for item in facts.get("selected_sectors", [])[:8]
            if isinstance(item, Mapping)
        ]
        technicals_raw: Mapping[str, Any] = (
            cast(Mapping[str, Any], facts.get("technicals"))
            if isinstance(facts.get("technicals"), Mapping)
            else {}
        )
        technicals: list[dict[str, Any]] = []
        for item in list(technicals_raw.values())[:8]:
            if not isinstance(item, Mapping):
                continue
            technical = row_subset(item, ("code", "name", "close", "trend", "supports", "resistances"))
            moving_averages = item.get("moving_averages")
            if isinstance(moving_averages, Mapping):
                technical["moving_averages"] = row_subset(
                    moving_averages, ("ma_5", "ma_10", "ma_20")
                )
            technicals.append(technical)
        # Keep the paid context balanced.  Importance-sorted feeds can otherwise
        # be dominated by one overseas publisher, leaving the model without any
        # Chinese-market catalyst despite those records existing in the snapshot.
        raw_news = [item for item in facts.get("news", []) if isinstance(item, Mapping)]
        china_news = [item for item in raw_news if str(item.get("region") or "").lower() == "china"]
        overseas_news = [item for item in raw_news if item not in china_news]
        selected_news: list[Mapping[str, Any]] = []
        for bucket, limit in ((china_news, 7), (overseas_news, 5)):
            for item in bucket:
                if item not in selected_news:
                    selected_news.append(item)
                if sum(candidate in bucket for candidate in selected_news) >= limit:
                    break
        for item in raw_news:
            if len(selected_news) >= 12:
                break
            if item not in selected_news:
                selected_news.append(item)

        news: list[dict[str, Any]] = []
        for item in selected_news[:12]:
            compact = row_subset(
                item, ("title", "source", "published_at", "summary", "url", "category", "region")
            )
            if isinstance(compact.get("summary"), str):
                compact["summary"] = " ".join(compact["summary"].split())[:320]
            news.append(compact)
        quality_raw: Mapping[str, Any] = (
            cast(Mapping[str, Any], facts.get("data_quality"))
            if isinstance(facts.get("data_quality"), Mapping)
            else {}
        )
        quality = {
            "is_valid": bool(quality_raw.get("is_valid", False)),
            "issues": [str(item)[:180] for item in quality_raw.get("issues", [])[:8]],
        }
        context: dict[str, Any] = {
            "review_date": facts.get("review_date"),
            "market": market,
            "ranking": {
                "top_gainers": [
                    row_subset(item, ("code", "name", "change_pct", "amount"))
                    for item in ranking.get("top_gainers", [])[:5]
                    if isinstance(item, Mapping)
                ],
                "top_losers": [
                    row_subset(item, ("code", "name", "change_pct", "amount"))
                    for item in ranking.get("top_losers", [])[:5]
                    if isinstance(item, Mapping)
                ],
            },
            "selected_sectors": sectors,
            "technicals": technicals,
            "news": news,
            "data_quality": quality,
        }
        max_chars = self.settings.deepseek_llm_context_max_chars

        def context_size() -> int:
            return len(json.dumps(context, ensure_ascii=False, separators=(",", ":")))

        # Prune least decision-useful detail first. This must honour the configured
        # input cap even when a provider supplies unusually verbose metadata.
        while context_size() > max_chars:
            if len(context["news"]) > 3:
                context["news"].pop()
            elif any(item.get("summary") for item in context["news"]):
                for item in context["news"]:
                    item.pop("summary", None)
            elif context["data_quality"]["issues"]:
                context["data_quality"]["issues"].pop()
            elif len(context["technicals"]) > 4:
                context["technicals"].pop()
            elif len(context["selected_sectors"]) > 4:
                context["selected_sectors"].pop()
            elif len(context["market"]) > 6:
                context["market"].pop()
            elif len(context["technicals"]) > 2:
                context["technicals"].pop()
            elif len(context["selected_sectors"]) > 2:
                context["selected_sectors"].pop()
            elif len(context["market"]) > 3:
                context["market"].pop()
            elif context["news"]:
                context["news"].pop()
            else:
                # The remaining compact facts are already at their minimum row
                # counts. Remove optional display fields before accepting an input
                # larger than the configured paid-model context cap.
                changed = False
                for item in context["market"]:
                    changed = item.pop("amount", None) is not None or changed
                for item in context["selected_sectors"]:
                    changed = item.pop("amount", None) is not None or changed
                for item in context["ranking"]["top_gainers"] + context["ranking"]["top_losers"]:
                    changed = item.pop("amount", None) is not None or changed
                for item in context["technicals"]:
                    changed = item.pop("moving_averages", None) is not None or changed
                    changed = item.pop("supports", None) is not None or changed
                    changed = item.pop("resistances", None) is not None or changed
                if not changed:
                    break
        return context

    def _persist_job(self, job: Mapping[str, Any]) -> None:
        self.database.create_all()
        with self.database.session() as session:
            JobRepository(session).upsert(job)

    def _existing(self, review_date: date) -> PipelineResult | None:
        self.database.create_all()
        try:
            with self.database.session() as session:
                record = ReviewRepository(session).get(review_date)
                version = record.version
                facts = version.facts_snapshot or {}
                report = version.report_json or {}
                source = version.source_snapshot or {}
                return PipelineResult(
                    job_id=str((source.get("job") or {}).get("job_id") or "existing"),
                    review_date=review_date,
                    status=version.status,
                    is_mock=record.review.is_mock,
                    facts_version=str(facts.get("facts_version") or ""),
                    report_version=str(report.get("report_version") or ""),
                    output_dir=self._path("reports", review_date),
                    assets=dict(version.assets_snapshot or {}),
                    data_quality=dict(source.get("data_quality") or {}),
                    validation=dict(version.validation_snapshot or {}),
                    reused=True,
                    message="Existing dated review reused; pass --force to create a new draft.",
                )
        except ReviewNotFoundError:
            return None

    def run(
        self,
        review_date: date | datetime | str | None = None,
        *,
        force: bool = False,
        skip_news: bool = False,
        skip_llm: bool = False,
        skip_charts: bool = False,
        mock: bool | None = None,
        include_same_day_us: bool = False,
    ) -> PipelineResult:
        desired_date = _as_date(review_date)
        requested_mock = (
            bool(getattr(self._market_provider, "is_mock", False))
            if self._market_provider is not None
            else self.settings.mock_mode
            if mock is None
            else mock
        )
        effective_force = force
        if not force:
            existing = self._existing(desired_date)
            if existing is not None:
                if existing.is_mock == requested_mock:
                    return existing
                # A real run must never masquerade as a previously generated
                # mock draft (or overwrite it in place).  Preserve immutable
                # history by creating a distinct version after this run.
                effective_force = True
                logger.info(
                    "existing_review_mode_mismatch",
                    extra={
                        "review_date": desired_date.isoformat(),
                        "existing_is_mock": existing.is_mock,
                        "requested_is_mock": requested_mock,
                    },
                )
        job_id = uuid4().hex
        started = perf_counter()
        lock_path = self.data_dir / "tmp" / f"daily-review-{desired_date.isoformat()}.lock"
        job: dict[str, Any] = {
            "job_id": job_id,
            "review_date": desired_date,
            "stage": "starting",
            "status": "running",
            "started_at": datetime.now(UTC),
        }
        self._persist_job(job)
        try:
            with FileRunLock(lock_path):
                result = self._run_locked(
                    desired_date,
                    job_id=job_id,
                    force=effective_force,
                    skip_news=skip_news,
                    skip_llm=skip_llm,
                    skip_charts=skip_charts,
                    mock=mock,
                    include_same_day_us=include_same_day_us,
                )
            job.update(
                {
                    "stage": "completed",
                    "status": "completed",
                    "completed_at": datetime.now(UTC),
                    "elapsed_ms": round((perf_counter() - started) * 1000),
                }
            )
            self._persist_job(job)
            return result
        except Exception as exc:
            job.update(
                {
                    "stage": "failed",
                    "status": "failed",
                    "completed_at": datetime.now(UTC),
                    "elapsed_ms": round((perf_counter() - started) * 1000),
                    "error_type": type(exc).__name__,
                }
            )
            self._persist_job(job)
            logger.exception(
                "daily_review_failed",
                extra={
                    "job_id": job_id,
                    "review_date": desired_date.isoformat(),
                    "error_type": type(exc).__name__,
                },
            )
            raise

    def _run_locked(
        self,
        desired_date: date,
        *,
        job_id: str,
        force: bool,
        skip_news: bool,
        skip_llm: bool,
        skip_charts: bool,
        mock: bool | None,
        include_same_day_us: bool,
    ) -> PipelineResult:
        provider = self._provider(desired_date, mock)
        is_mock = bool(getattr(provider, "is_mock", False))
        with self._context(provider):
            trade_date = self._trading_day(provider, desired_date)
            instruments = list(getattr(provider, "list_instruments", lambda: [])())
            instrument_codes = [
                str(getattr(item, "code", "")) for item in instruments if getattr(item, "code", "")
            ]
            if not instrument_codes:
                instrument_codes = list(CORE_INSTRUMENTS)
            # Same-day A-share closing data and US overnight data use different
            # completed-session cutoffs. Exclude the US benchmarks here; they are
            # appended below from the prior completed US session.
            same_day_instrument_codes = [
                code for code in instrument_codes if code not in OVERSEAS_MARKET_INSTRUMENTS
            ]
            market_frame = provider.get_history_quotes(
                same_day_instrument_codes, trade_date, trade_date, OHLCV_INDICATORS
            )
            universe_frame = provider.get_sector_universe()
            universe = pd.DataFrame(_records(universe_frame))
            if universe.empty:
                raise IFindEmptyDataError("Sector universe is empty")
            sector_codes = [
                str(value) for value in universe.get("code", pd.Series(dtype=str)).tolist() if value
            ]
            sector_frame = provider.get_history_quotes(
                sector_codes, trade_date, trade_date, OHLCV_INDICATORS
            )
            sector_frame = pd.DataFrame(_records(sector_frame))
            if sector_frame.empty:
                raise IFindEmptyDataError("Sector cross-section is empty")
            category_column = "sector_type" if "sector_type" in universe.columns else "category"
            merge_columns = [
                column for column in ("code", "name", category_column) if column in universe.columns
            ]
            cross_section = sector_frame.merge(
                universe[merge_columns], on="code", how="inner", suffixes=("", "_universe")
            )
            if "name_universe" in cross_section:
                cross_section["name"] = cross_section["name_universe"].fillna(
                    cross_section.get("name")
                )
            if category_column in cross_section:
                cross_section["category"] = cross_section[category_column]
            cross_section["trade_date"] = cross_section.get("date", trade_date)

            market_quality = self.quality.assess_ohlcv(
                market_frame, as_of=trade_date, require_pre_close=True, dataset="core_market"
            )
            sector_quality = self.quality.assess_cross_section(cross_section, as_of=trade_date)

            # US equities are unfinished at the A-share close, but are completed
            # by the following Beijing morning.  The explicit flag is used only
            # by the 07:30 morning runner; normal close-time runs stay conservative.
            overseas_as_of = self._latest_completed_overseas_session(
                provider, trade_date, include_review_date=include_same_day_us
            )
            overseas_frame = pd.DataFrame()
            overseas_issue: str | None = None
            try:
                overseas_frame = pd.DataFrame(
                    _records(provider.get_history_quotes(
                        list(OVERNIGHT_OVERSEAS_INSTRUMENTS), overseas_as_of, overseas_as_of, OHLCV_INDICATORS
                    ))
                )
                overseas_frame = _rows_as_of(overseas_frame, overseas_as_of)
                if not overseas_frame.empty:
                    overseas_frame["overnight_reference"] = True
            except Exception as exc:  # overseas data absence must not block domestic publication
                overseas_issue = f"{type(exc).__name__}: {str(exc)[:160]}"
                logger.warning(
                    "overnight_overseas_quotes_unavailable",
                    extra={"review_date": trade_date.isoformat(), "overseas_as_of": overseas_as_of.isoformat(), "error_type": type(exc).__name__},
                )
            missing_overseas = _missing_ohlc_codes(
                overseas_frame, OVERNIGHT_OVERSEAS_INSTRUMENTS, as_of=overseas_as_of
            )
            if missing_overseas and overseas_issue is None:
                overseas_issue = "No usable overseas OHLC for: " + ", ".join(missing_overseas)
            # Hong Kong's close is a same-day reference, unlike US markets.
            # Keep it in a separate non-blocking request: an unavailable Hong Kong
            # entitlement must never prevent the A-share review from publishing.
            hong_kong_frame = pd.DataFrame()
            hong_kong_issue: str | None = None
            try:
                hong_kong_frame = pd.DataFrame(
                    _records(
                        provider.get_history_quotes(
                            list(SAME_DAY_OVERSEAS_INSTRUMENTS),
                            trade_date,
                            trade_date,
                            OHLCV_INDICATORS,
                        )
                    )
                )
                hong_kong_frame = _rows_as_of(hong_kong_frame, trade_date)
                if not hong_kong_frame.empty:
                    hong_kong_frame["same_day_overseas_reference"] = True
            except Exception as exc:  # Hong Kong data absence must not block publication.
                hong_kong_issue = f"{type(exc).__name__}: {str(exc)[:160]}"
                logger.warning(
                    "same_day_hong_kong_quotes_unavailable",
                    extra={"review_date": trade_date.isoformat(), "error_type": type(exc).__name__},
                )
            missing_hong_kong = _missing_ohlc_codes(
                hong_kong_frame, SAME_DAY_OVERSEAS_INSTRUMENTS, as_of=trade_date
            )
            if missing_hong_kong and hong_kong_issue is None:
                hong_kong_issue = "No usable Hong Kong OHLC for: " + ", ".join(missing_hong_kong)
            # Keep overseas close data explicitly separate until their respective
            # sessions are known to be valid, then append only real rows to the
            # A-share close snapshot. This also avoids pandas warnings when a
            # provider returns an empty placeholder frame for an index.
            market_parts = [
                pd.DataFrame(_records(market_frame)),
                overseas_frame,
                hong_kong_frame,
            ]
            market_frame = _concat_non_empty_frames(market_parts)

            quality_payload: dict[str, Any] = {
                "is_valid": market_quality.is_valid and sector_quality.is_valid,
                "market": market_quality.to_dict(),
                "sectors": sector_quality.to_dict(),
                "overseas": {
                    "overnight_as_of": overseas_as_of.isoformat(),
                    "overnight_session_mode": (
                        "same_review_date_morning" if include_same_day_us else "prior_completed_session"
                    ),
                    "overnight_requested_codes": list(OVERNIGHT_OVERSEAS_INSTRUMENTS),
                    "overnight_returned_rows": int(len(overseas_frame.index)),
                    "overnight_is_available": not overseas_frame.empty,
                    "overnight_issue": overseas_issue,
                    "hong_kong_as_of": trade_date.isoformat(),
                    "hong_kong_requested_codes": list(SAME_DAY_OVERSEAS_INSTRUMENTS),
                    "hong_kong_returned_rows": int(len(hong_kong_frame.index)),
                    "hong_kong_is_available": not hong_kong_frame.empty,
                    "hong_kong_issue": hong_kong_issue,
                },
                "issues": [
                    *market_quality.to_dict()["issues"],
                    *sector_quality.to_dict()["issues"],
                ],
            }
            ranking = self.ranking.rank(cross_section, review_date=trade_date, top_n=5)
            selected = [item.to_dict() for item in ranking.selected]
            if not selected:
                raise DataValidationError("No valid sectors available for ranking")

            # Persist full raw cross-sections first.  The selected-sector history is
            # intentionally the only long history request, keeping the collector scoped.
            raw_dir = self._path("raw", trade_date)
            processed_dir = self._path("processed", trade_date)
            self._atomic_parquet(
                raw_dir / "core_market.parquet", pd.DataFrame(_records(market_frame))
            )
            self._atomic_parquet(raw_dir / "sector_cross_section.parquet", cross_section)
            ranking_dir = self._path("sector_rankings", trade_date)
            ranking_frame = pd.DataFrame([item.to_dict() for item in ranking.full_ranking])
            self._atomic_parquet(ranking_dir / "full_ranking.parquet", ranking_frame)
            self._atomic_json(
                ranking_dir / "selected_sectors.json",
                {
                    "top_gainers": [item.to_dict() for item in ranking.top_gainers],
                    "top_losers": [item.to_dict() for item in ranking.top_losers],
                },
            )

            calendar = provider.get_trading_calendar(
                trade_date - timedelta(days=500), trade_date, "CN"
            )
            start_date = calendar[-260] if len(calendar) >= 260 else min(calendar)
            instrument_names = {
                str(getattr(item, "code", "")): str(getattr(item, "name", ""))
                for item in instruments
                if getattr(item, "code", "")
            }
            chart_targets: list[dict[str, str]] = [
                {
                    "code": code,
                    "name": CHART_DISPLAY_NAMES.get(code) or instrument_names.get(code, code),
                    "group": "A股核心指数",
                }
                for code in DOMESTIC_CHART_INSTRUMENTS
            ]
            chart_targets.extend(
                {
                    "code": code,
                    "name": CHART_DISPLAY_NAMES.get(code) or instrument_names.get(code, code),
                    "group": "隔夜海外市场",
                }
                for code in OVERNIGHT_OVERSEAS_INSTRUMENTS
            )
            chart_targets.extend(
                {
                    "code": code,
                    "name": CHART_DISPLAY_NAMES.get(code) or instrument_names.get(code, code),
                    "group": "\u6e2f\u80a1\u5e02\u573a\uff08\u5f53\u65e5\u6536\u76d8\uff09",
                }
                for code in SAME_DAY_OVERSEAS_INSTRUMENTS
            )
            chart_targets.extend(
                {
                    "code": str(item["code"]),
                    "name": str(item.get("name") or item["code"]),
                    "group": "强弱板块",
                }
                for item in selected
            )
            # Keep order stable and avoid duplicate requests if a provider ever
            # includes a benchmark in its sector universe.
            unique_targets: list[dict[str, str]] = []
            seen_chart_codes: set[str] = set()
            for target in chart_targets:
                if target["code"] not in seen_chart_codes:
                    seen_chart_codes.add(target["code"])
                    unique_targets.append(target)
            domestic_history_codes = [
                target["code"]
                for target in unique_targets
                if target["code"] not in OVERSEAS_MARKET_INSTRUMENTS
            ]
            overseas_history_codes = [
                target["code"]
                for target in unique_targets
                if target["code"] in OVERNIGHT_OVERSEAS_INSTRUMENTS
            ]
            hong_kong_history_codes = [
                target["code"]
                for target in unique_targets
                if target["code"] in SAME_DAY_OVERSEAS_INSTRUMENTS
            ]
            history_frames: list[pd.DataFrame] = []
            hong_kong_history = pd.DataFrame()
            overseas_history = pd.DataFrame()
            if domestic_history_codes:
                history_frames.append(
                    pd.DataFrame(
                        _records(
                            provider.get_history_quotes(
                                domestic_history_codes, start_date, trade_date, OHLCV_INDICATORS
                            )
                        )
                    )
                )
            if hong_kong_history_codes:
                try:
                    hong_kong_history = pd.DataFrame(
                        _records(
                            provider.get_history_quotes(
                                hong_kong_history_codes,
                                start_date,
                                trade_date,
                                OHLCV_INDICATORS,
                            )
                        )
                    )
                    if not hong_kong_history.empty:
                        history_frames.append(hong_kong_history)
                except Exception as exc:  # chart history is auxiliary to the fact snapshot
                    logger.warning(
                        "same_day_hong_kong_chart_history_unavailable",
                        extra={"review_date": trade_date.isoformat(), "error_type": type(exc).__name__},
                    )
            if overseas_history_codes:
                try:
                    overseas_history = pd.DataFrame(
                        _records(
                            provider.get_history_quotes(
                                overseas_history_codes,
                                start_date,
                                overseas_as_of,
                                OHLCV_INDICATORS,
                            )
                        )
                    )
                    # A 2026-07-24 A-share review must never draw an overseas chart
                    # using 2026-07-24 US data. Some vendors can include such a
                    # row despite an earlier requested end date, so keep only the
                    # last completed overseas session and all preceding bars.
                    if not overseas_history.empty and "date" in overseas_history.columns:
                        overseas_dates = pd.to_datetime(
                            overseas_history["date"], errors="coerce"
                        ).dt.date
                        overseas_history = overseas_history.loc[
                            overseas_dates.notna() & (overseas_dates <= overseas_as_of)
                        ].copy()
                    if not overseas_history.empty:
                        history_frames.append(overseas_history)
                except Exception as exc:  # chart history is auxiliary to the fact snapshot
                    logger.warning(
                        "overnight_overseas_chart_history_unavailable",
                        extra={
                            "review_date": trade_date.isoformat(),
                            "overseas_as_of": overseas_as_of.isoformat(),
                            "error_type": type(exc).__name__,
                        },
                    )
            non_empty_history_frames = [frame for frame in history_frames if not frame.empty]
            history_frame = _concat_non_empty_frames(non_empty_history_frames)

            # A verified latest historical bar can restore a missing one-day snapshot
            # from the same iFind source, without using substitutes from another vendor.
            if not history_frame.empty:
                recovered_overseas = _rows_as_of(
                    history_frame.loc[
                        history_frame["code"].astype(str).isin(OVERNIGHT_OVERSEAS_INSTRUMENTS)
                    ].copy(),
                    overseas_as_of,
                )
                missing_overseas = _missing_ohlc_codes(
                    overseas_frame, OVERNIGHT_OVERSEAS_INSTRUMENTS, as_of=overseas_as_of
                )
                if missing_overseas and not recovered_overseas.empty:
                    recovered_overseas = recovered_overseas.loc[
                        recovered_overseas["code"].astype(str).isin(missing_overseas)
                    ].copy()
                    if not recovered_overseas.empty:
                        recovered_overseas["overnight_reference"] = True
                        overseas_frame = _concat_non_empty_frames(
                            [overseas_frame, recovered_overseas]
                        )
                        market_frame = _concat_non_empty_frames(
                            [market_frame, recovered_overseas]
                        )
                recovered_hong_kong = _rows_as_of(
                    history_frame.loc[
                        history_frame["code"].astype(str).isin(SAME_DAY_OVERSEAS_INSTRUMENTS)
                    ].copy(),
                    trade_date,
                )
                missing_hong_kong = _missing_ohlc_codes(
                    hong_kong_frame, SAME_DAY_OVERSEAS_INSTRUMENTS, as_of=trade_date
                )
                if missing_hong_kong and not recovered_hong_kong.empty:
                    recovered_hong_kong = recovered_hong_kong.loc[
                        recovered_hong_kong["code"].astype(str).isin(missing_hong_kong)
                    ].copy()
                    if not recovered_hong_kong.empty:
                        recovered_hong_kong["same_day_overseas_reference"] = True
                        hong_kong_frame = _concat_non_empty_frames(
                            [hong_kong_frame, recovered_hong_kong]
                        )
                        market_frame = _concat_non_empty_frames(
                            [market_frame, recovered_hong_kong]
                        )

            # Refresh availability after recovery so the fact snapshot, report table,
            # and chart all describe the same actual overseas observations.
            missing_overseas = _missing_ohlc_codes(
                overseas_frame, OVERNIGHT_OVERSEAS_INSTRUMENTS, as_of=overseas_as_of
            )
            missing_hong_kong = _missing_ohlc_codes(
                hong_kong_frame, SAME_DAY_OVERSEAS_INSTRUMENTS, as_of=trade_date
            )
            quality_payload["overseas"].update(
                {
                    "overnight_returned_rows": int(len(overseas_frame.index)),
                    "overnight_is_available": not overseas_frame.empty,
                    "overnight_issue": (
                        None
                        if not missing_overseas
                        else "No usable overseas OHLC for: " + ", ".join(missing_overseas)
                    ),
                    "hong_kong_returned_rows": int(len(hong_kong_frame.index)),
                    "hong_kong_is_available": not hong_kong_frame.empty,
                    "hong_kong_issue": (
                        None
                        if not missing_hong_kong
                        else "No usable Hong Kong OHLC for: " + ", ".join(missing_hong_kong)
                    ),
                }
            )
            technicals: dict[str, Any] = {}
            chart_assets: list[dict[str, Any]] = []
            generated_root = (
                self.root_dir
                / "market_review"
                / "app"
                / "static"
                / "generated"
                / trade_date.isoformat()
            )
            unavailable_overseas_charts: list[str] = []
            available_overseas_charts: list[str] = []
            for target in unique_targets:
                code = target["code"]
                name = target["name"]
                slug = code.replace(".", "_")
                processed_path = processed_dir / f"{slug}.parquet"
                bars = history_frame.loc[history_frame["code"] == code].copy()
                chart_as_of_date = (
                    overseas_as_of if code in OVERNIGHT_OVERSEAS_INSTRUMENTS else trade_date
                )
                stale_history = False
                if code in OVERSEAS_MARKET_INSTRUMENTS:
                    # Do not label an old row as the requested overseas session.
                    # This second guard also covers merged primary/fallback history.
                    stale_history = bool(_missing_ohlc_codes(bars, [code], as_of=chart_as_of_date))
                    if stale_history:
                        bars = pd.DataFrame(columns=bars.columns)
                chart_info: dict[str, Any] = {
                    "code": code,
                    "name": name,
                    "group": target["group"],
                    "ohlcv": _records(bars),
                    "data_available": not bars.empty,
                }
                if bars.empty:
                    # Never create a visually plausible but empty K-line chart. It
                    # is better to record the unavailable source explicitly than to
                    # label an A-share review date as an overseas market close.
                    chart_info["fallback_reason"] = (
                        f"history_not_current_as_of_{chart_as_of_date.isoformat()}"
                        if stale_history
                        else "no_history_available"
                    )
                    if code in OVERSEAS_MARKET_INSTRUMENTS:
                        unavailable_overseas_charts.append(code)
                    for stale_path in (
                        processed_path,
                        self._path("charts", trade_date) / f"{slug}.html",
                        self._path("charts", trade_date) / f"{slug}.png",
                        generated_root / f"{slug}.html",
                        generated_root / f"{slug}.png",
                    ):
                        stale_path.unlink(missing_ok=True)
                    chart_assets.append(chart_info)
                    continue

                self._atomic_parquet(processed_path, bars)
                analysis = self.technicals.analyze(
                    bars,
                    code=code,
                    as_of=chart_as_of_date,
                    windows=(5, 10, 20, 60, 120, 250),
                )
                technicals[code] = {"name": name, **analysis.to_dict()}
                chart_info["technical"] = technicals[code]
                if code in OVERSEAS_MARKET_INSTRUMENTS:
                    available_overseas_charts.append(code)
                if not skip_charts:
                    chart_as_of = analysis.as_of.isoformat() if analysis.as_of else chart_as_of_date.isoformat()
                    chart_title = f"{name} K线图（截至 {chart_as_of}）"
                    option = self.charts.build_option(bars, title=chart_title, technical=analysis)
                    html_path = self._path("charts", trade_date) / f"{slug}.html"
                    png_path = self._path("charts", trade_date) / f"{slug}.png"
                    self.charts.render_html(option, html_path, title=f"{name} chart")
                    rendered = self.charts.render_png(html_path, png_path)
                    static_html = generated_root / html_path.name
                    static_html.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(html_path, static_html)
                    chart_info.update(
                        {
                            "html_path": str(html_path),
                            "option": option,
                            "rendered": rendered.to_dict(),
                        }
                    )
                    if rendered.png_path:
                        static_png = generated_root / rendered.png_path.name
                        shutil.copy2(rendered.png_path, static_png)
                        chart_info["asset_path"] = (
                            f"generated/{trade_date.isoformat()}/{static_png.name}"
                        )
                    else:
                        chart_info["fallback_reason"] = rendered.fallback_reason
                chart_assets.append(chart_info)
            quality_payload["overseas"]["chart_history_available_codes"] = available_overseas_charts
            quality_payload["overseas"]["chart_history_missing_codes"] = unavailable_overseas_charts

            selected_maps = [dict(item) for item in selected]
            news_items: list[Any]
            news_matches: list[Any]
            news_quality: dict[str, Any]
            news_provenance: dict[str, Any]
            if skip_news:
                news_items, news_matches = [], []
                news_quality = {
                    "dataset": "news_rss",
                    "checked_rows": 0,
                    "valid_rows": 0,
                    "is_valid": True,
                    "issues": [],
                }
                news_provenance = {
                    "provider": "rss_atom",
                    "status": "skipped",
                    "source_count": None,
                    "failed_sources": [],
                    "fetched_items": 0,
                    "normalized_items": 0,
                    "retained_items": 0,
                    "max_items": self.settings.news_max_items,
                }
            elif is_mock:
                news_items = self.news.mock_items(trade_date, selected_maps)
                news_matches = self.news.match_to_sectors(news_items, selected_maps)
                news_quality = {
                    "dataset": "news_mock",
                    "checked_rows": len(news_items),
                    "valid_rows": len(news_items),
                    "is_valid": True,
                    "issues": [],
                }
                news_provenance = {
                    "provider": "mock",
                    "status": "completed",
                    "source_count": 0,
                    "failed_sources": [],
                    "fetched_items": len(news_items),
                    "normalized_items": len(news_items),
                    "retained_items": len(news_items),
                    "max_items": self.settings.news_max_items,
                }
            else:
                news_items, news_matches, news_quality, news_provenance = self._collect_real_news(
                    trade_date, selected_maps
                )
            quality_payload["news"] = news_quality
            quality_payload["issues"].extend(news_quality["issues"])
            quality_payload["is_valid"] = bool(
                quality_payload["is_valid"] and news_quality["is_valid"]
            )
            normalized_news = [self._news_dict(item) for item in news_items]
            normalized_matches = [self._news_dict(item) for item in news_matches]
            market_rows = _records(market_frame)
            # Keep a portable, content-addressed chart manifest in the facts
            # snapshot.  Absolute local paths belong to run artifacts, not to a
            # reproducible facts version.  The PNG hash ties exported documents
            # and the web chart to the same generated visual.
            chart_manifest: list[dict[str, Any]] = []
            chart_export_paths: list[dict[str, str]] = []
            for chart in chart_assets:
                rendered_payload = chart.get("rendered")
                chart_png_path = (
                    Path(str(rendered_payload.get("png_path")))
                    if isinstance(rendered_payload, Mapping) and rendered_payload.get("png_path")
                    else None
                )
                chart_sha256 = None
                if chart_png_path and chart_png_path.exists():
                    chart_sha256 = sha256(chart_png_path.read_bytes()).hexdigest()
                    chart_export_paths.append(
                        {
                            "name": str(chart["name"]),
                            "path": str(chart_png_path),
                            "group": str(chart.get("group") or "未分组"),
                            "code": str(chart.get("code") or ""),
                            "technical": chart.get("technical") or {},
                        }
                    )
                chart_manifest.append(
                    {
                        "code": str(chart["code"]),
                        "name": str(chart["name"]),
                        "group": str(chart.get("group") or "未分组"),
                        "asset_path": chart.get("asset_path"),
                        "rendered": bool(chart_png_path and chart_png_path.exists()),
                        "sha256": chart_sha256,
                    }
                )
            charts_version = sha256(
                json.dumps(
                    chart_manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
            ).hexdigest()
            facts = self.facts_service.build(
                review_date=trade_date,
                market=market_rows,
                ranking=ranking.to_dict(),
                selected_sectors=selected_maps,
                technicals=technicals,
                news=normalized_news,
                news_matches=normalized_matches,
                data_quality=quality_payload,
                provenance={
                    "market_provider": "mock" if is_mock else "ifind_sdk",
                    "is_mock": is_mock,
                    "news": news_provenance,
                },
                extras={
                    "chart_assets": chart_manifest,
                    "charts_version": charts_version,
                    "news_snapshot": trade_date.isoformat(),
                    "overseas_market_as_of": overseas_as_of.isoformat(),
                    "hong_kong_market_as_of": trade_date.isoformat(),
                    "is_mock": is_mock,
                },
            )
            # Always create a fact-only baseline first.  It is the safe fallback,
            # the audit record, and the only draft supplied to the optional LLM.
            deterministic = self.reports.build(facts)
            facts_validation = self.validator.validate_facts(facts)

            llm_report: dict[str, Any] | None = None
            llm_state = "skipped"
            investment_manager_brief: Mapping[str, Any] | None = None
            llm = self._llm(is_mock)
            if not skip_llm:
                try:
                    llm_context = self._llm_context(facts.to_dict())
                    response = llm.generate_report(
                        llm_context, deterministic.markdown, require_json=True
                    )
                    llm_report = {
                        "content": response.content,
                        "model": response.model,
                        "parsed_json": response.parsed_json,
                        "usage": response.usage,
                        "is_mock": response.is_mock,
                        "context_chars": len(
                            json.dumps(llm_context, ensure_ascii=False, separators=(",", ":"))
                        ),
                    }
                    parsed_llm = response.parsed_json
                    if isinstance(parsed_llm, Mapping):
                        candidate = parsed_llm.get("investment_manager_brief")
                        if isinstance(candidate, Mapping):
                            investment_manager_brief = dict(candidate)
                    llm_state = "completed"
                except Exception as exc:  # Deterministic report remains the safe fallback.
                    llm_state = f"fallback:{type(exc).__name__}"
                    # Retain only a short, redacted diagnosis for local debugging. Never
                    # persist request bodies, model reasoning, credentials, or raw output.
                    error_reason = _safe_json(str(exc))
                    llm_report = {
                        "status": llm_state,
                        "error_reason": str(error_reason)[:300],
                    }
                    logger.warning(
                        "llm_report_fallback",
                        extra={"error_type": type(exc).__name__, "job_id": job_id},
                    )

            # The final presentation incorporates the validated LLM paragraph when
            # available, while the deterministic baseline remains separately stored.
            report = self.reports.build(
                facts, investment_manager_brief=investment_manager_brief
            )
            report_validation = self.validator.validate_report(report, facts)
            validation = {
                "facts": facts_validation.to_dict(),
                "report": report_validation.to_dict(),
                "is_valid": facts_validation.is_valid and report_validation.is_valid,
            }

            report_dir = self._path("reports", trade_date)
            facts.write_json(report_dir / "facts.json")
            self._atomic_json(report_dir / "deterministic.json", deterministic.to_dict())
            (report_dir / "deterministic.md").write_text(
                deterministic.markdown + "\n", encoding="utf-8"
            )
            self._atomic_json(report_dir / "report.json", report.to_dict())
            (report_dir / "report.md").write_text(report.markdown + "\n", encoding="utf-8")
            self._atomic_json(report_dir / "generated.json", llm_report or {"status": llm_state})
            self._atomic_json(report_dir / "validation.json", validation)
            # Persist the attributed news snapshot under its own dated tree so a desk
            # can audit exactly what was collected, from which sources, and how it was
            # matched to the selected sectors — independent of the report payload.
            news_dir = self._path("news", trade_date)
            self._atomic_json(
                news_dir / "news_items.json",
                {
                    "review_date": trade_date.isoformat(),
                    "items": normalized_news,
                    "sector_matches": normalized_matches,
                },
            )
            self._atomic_json(
                news_dir / "fetch_report.json",
                {
                    "review_date": trade_date.isoformat(),
                    "provenance": news_provenance,
                    "quality": news_quality,
                    "retained_items": len(normalized_news),
                    "sector_matches": len(normalized_matches),
                    "is_mock": is_mock,
                },
            )
            self._persist_news(trade_date, normalized_news, news_provenance, news_quality)
            exports = self.documents.export_all(
                report,
                facts,
                self._path("exports", trade_date),
                chart_paths=chart_export_paths,
            )
            assets = {key: value.to_dict() for key, value in exports.items()}
            self._atomic_json(report_dir / "assets.json", assets)

            validation_passed = validation["is_valid"] and quality_payload["is_valid"]
            if not validation_passed:
                status = "validation_failed"
            elif self.settings.auto_publish:
                # Local deployments may explicitly opt into publish-on-success.
                # Failed validation can never reach this branch.
                status = "published"
                logger.info("report_auto_published", extra={"job_id": job_id})
            else:
                status = "pending_review"
            snapshot = {
                "review_date": trade_date,
                "status": status,
                "is_mock": is_mock,
                "facts": facts.to_dict(),
                "report": report.to_dict(),
                "deterministic_report": deterministic.to_dict(),
                "llm_report": llm_report,
                "validation": validation,
                "charts": {"charts": chart_assets, "charts_version": charts_version},
                "assets": assets,
                "data_quality": quality_payload,
                "usage": {
                    "llm_state": llm_state,
                    "news_collection": news_provenance,
                },
                "job": {
                    "job_id": job_id,
                    "review_date": trade_date.isoformat(),
                    "stage": "completed",
                    "status": status,
                },
                "data_updated_at": datetime.now(UTC),
            }
            self.database.create_all()
            with self.database.session() as session:
                ReviewRepository(session).save_generated_snapshot(
                    snapshot, create_new_version=force
                )
                JobRepository(session).upsert(
                    {
                        "job_id": job_id,
                        "review_date": trade_date,
                        "stage": "completed",
                        "status": "completed",
                        "data_quality": quality_payload,
                        "details": {
                            "provider_health": provider.health_check(),
                            "llm_state": llm_state,
                            "news_collection": news_provenance,
                        },
                    }
                )
            return PipelineResult(
                job_id,
                trade_date,
                status,
                is_mock,
                facts.facts_version,
                report.report_version,
                report_dir,
                assets,
                quality_payload,
                validation,
            )

    def load_saved_review(
        self, review_date: date | datetime | str, *, version: int | None = None
    ) -> dict[str, Any]:
        """Load a durable snapshot for export/review utilities without refetching data."""
        target = _as_date(review_date)
        self.database.create_all()
        with self.database.session() as session:
            record = ReviewRepository(session).get(target, version=version)
            return {
                "review_date": target.isoformat(),
                "status": record.version.status,
                "facts": record.version.facts_snapshot or {},
                "report": record.version.report_json
                or record.version.deterministic_report_json
                or {},
                "assets": record.version.assets_snapshot or {},
                "validation": record.version.validation_snapshot or {},
                "charts": record.version.charts_snapshot or {},
            }


def run_daily_review(**kwargs: Any) -> PipelineResult:
    return DailyReviewPipeline().run(**kwargs)


__all__ = ["DailyReviewPipeline", "FileRunLock", "PipelineResult", "run_daily_review"]
