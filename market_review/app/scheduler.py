"""Small, injectable APScheduler wrapper for the daily-review pipeline.

It schedules weekdays by default and asks an injected trading-calendar predicate
before it runs.  This avoids hard-coding holiday assumptions while keeping a
usable local development default.
"""

from __future__ import annotations

import argparse
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from threading import Event, Lock
from typing import Any, Protocol

from .config import Settings, get_settings
from .logging_config import redact_sensitive_data

logger = logging.getLogger("market_review.scheduler")


class DailyReviewRunner(Protocol):
    def run(
        self,
        review_date: date,
        *,
        force: bool = False,
        skip_news: bool = False,
        skip_llm: bool = False,
        skip_charts: bool = False,
        mock: bool | None = None,
    ) -> Any: ...

    def collect_news(self, review_date: date, *, as_of: datetime | None = None) -> Any: ...


# The review spec's intraday news checkpoints (local APP_TIMEZONE): pre-open, midday,
# post-close, and the run-up to the evening review.  Off-round minutes are intentional.
DEFAULT_NEWS_FETCH_TIMES: tuple[tuple[int, int], ...] = (
    (8, 0),
    (12, 0),
    (15, 10),
    (17, 30),
    (18, 0),
    (18, 30),
)


@dataclass(frozen=True)
class ScheduledRunResult:
    review_date: date
    status: str
    message: str
    result: Any | None = None


def weekday_trading_day(day: date) -> bool:
    """Safe local fallback; production should inject the real trading calendar."""

    return day.weekday() < 5


class DailyReviewScheduler:
    """Coordinate scheduled pipeline runs without overlapping local executions."""

    def __init__(
        self,
        pipeline: DailyReviewRunner,
        *,
        settings: Settings | None = None,
        is_trading_day: Callable[[date], bool] = weekday_trading_day,
        hour: int = 18,
        minute: int = 30,
        news_fetch_times: Sequence[tuple[int, int]] = DEFAULT_NEWS_FETCH_TIMES,
    ) -> None:
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            raise ValueError("hour and minute must form a valid local time")
        for fetch_hour, fetch_minute in news_fetch_times:
            if not 0 <= fetch_hour <= 23 or not 0 <= fetch_minute <= 59:
                raise ValueError("news_fetch_times must be valid local (hour, minute) pairs")
        self.pipeline = pipeline
        self.settings = settings or get_settings()
        self.is_trading_day = is_trading_day
        self.hour = hour
        self.minute = minute
        self.news_fetch_times = tuple(news_fetch_times)
        self._lock = Lock()
        self._news_lock = Lock()
        self._scheduler: Any | None = None

    def run_once(self, review_date: date | None = None) -> ScheduledRunResult:
        target = review_date or datetime.now().date()
        if not self.is_trading_day(target):
            return ScheduledRunResult(target, "skipped", "not_a_trading_day")
        if not self._lock.acquire(blocking=False):
            return ScheduledRunResult(target, "skipped", "run_already_in_progress")
        try:
            result = self.pipeline.run(target, force=False, mock=self.settings.mock_mode)
            logger.info(
                "scheduled_review_completed",
                extra={"review_date": target.isoformat(), "status": "completed"},
            )
            return ScheduledRunResult(target, "completed", "pipeline_completed", result)
        except Exception as exc:
            logger.exception(
                "scheduled_review_failed",
                extra={
                    "review_date": target.isoformat(),
                    "status": "failed",
                    "error_type": type(exc).__name__,
                },
            )
            return ScheduledRunResult(target, "failed", redact_sensitive_data(str(exc)))
        finally:
            self._lock.release()

    def run_news_once(self, review_date: date | None = None) -> ScheduledRunResult:
        """Collect an intraday news snapshot once, skipping non-trading days and overlaps."""

        target = review_date or datetime.now().date()
        if not self.is_trading_day(target):
            return ScheduledRunResult(target, "skipped", "not_a_trading_day")
        if not self._news_lock.acquire(blocking=False):
            return ScheduledRunResult(target, "skipped", "news_run_already_in_progress")
        try:
            result = self.pipeline.collect_news(target)
            logger.info(
                "scheduled_news_completed",
                extra={"review_date": target.isoformat(), "status": "completed"},
            )
            return ScheduledRunResult(target, "completed", "news_collected", result)
        except Exception as exc:
            logger.exception(
                "scheduled_news_failed",
                extra={
                    "review_date": target.isoformat(),
                    "status": "failed",
                    "error_type": type(exc).__name__,
                },
            )
            return ScheduledRunResult(target, "failed", redact_sensitive_data(str(exc)))
        finally:
            self._news_lock.release()

    def start(self) -> Any:
        """Start a background scheduler lazily so importing this module stays light."""

        if self._scheduler is not None:
            return self._scheduler
        try:
            from apscheduler.schedulers.background import BackgroundScheduler
            from apscheduler.triggers.cron import CronTrigger
        except ImportError as exc:
            raise RuntimeError("APScheduler is required to start the daily scheduler") from exc
        scheduler = BackgroundScheduler(timezone=self.settings.app_timezone)
        scheduler.add_job(
            self.run_once,
            trigger=CronTrigger(
                day_of_week="mon-fri",
                hour=self.hour,
                minute=self.minute,
                timezone=self.settings.app_timezone,
            ),
            id="daily_market_review",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60 * 30,
        )
        for fetch_hour, fetch_minute in self.news_fetch_times:
            scheduler.add_job(
                self.run_news_once,
                trigger=CronTrigger(
                    day_of_week="mon-fri",
                    hour=fetch_hour,
                    minute=fetch_minute,
                    timezone=self.settings.app_timezone,
                ),
                id=f"news_fetch_{fetch_hour:02d}{fetch_minute:02d}",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=60 * 20,
            )
        scheduler.start()
        self._scheduler = scheduler
        logger.info(
            "daily_scheduler_started",
            extra={
                "hour": self.hour,
                "minute": self.minute,
                "timezone": self.settings.app_timezone,
            },
        )
        return scheduler

    def shutdown(self, *, wait: bool = False) -> None:
        if self._scheduler is not None:
            self._scheduler.shutdown(wait=wait)
            self._scheduler = None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hour", type=int, default=18, help="scheduled hour in APP_TIMEZONE")
    parser.add_argument("--minute", type=int, default=30, help="scheduled minute in APP_TIMEZONE")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the weekday scheduler with direct iFind collection when real mode is enabled."""

    parser = build_parser()
    args = parser.parse_args(argv)
    settings = get_settings()
    from .pipeline import DailyReviewPipeline

    scheduler = DailyReviewScheduler(
        DailyReviewPipeline(settings=settings),
        settings=settings,
        hour=args.hour,
        minute=args.minute,
    )
    scheduler.start()
    try:
        Event().wait()
    except KeyboardInterrupt:
        logger.info("daily_scheduler_stopping")
    finally:
        scheduler.shutdown(wait=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "DEFAULT_NEWS_FETCH_TIMES",
    "DailyReviewRunner",
    "DailyReviewScheduler",
    "ScheduledRunResult",
    "build_parser",
    "main",
    "weekday_trading_day",
]
