"""Tests for the daily scheduler's review + multi-time news checkpoints."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import pytest
from market_review.app.config import Settings
from market_review.app.scheduler import DEFAULT_NEWS_FETCH_TIMES, DailyReviewScheduler

_DAY = date(2026, 7, 22)


class _FakeRunner:
    def __init__(self) -> None:
        self.review_calls: list[date] = []
        self.news_calls: list[date] = []

    def run(self, review_date: date, **_kwargs: Any) -> dict[str, Any]:
        self.review_calls.append(review_date)
        return {"status": "ok"}

    def collect_news(self, review_date: date, *, as_of: datetime | None = None) -> dict[str, Any]:
        self.news_calls.append(review_date)
        return {"retained_items": 0, "is_valid": True}


def _scheduler(runner: _FakeRunner, **kwargs: Any) -> DailyReviewScheduler:
    return DailyReviewScheduler(runner, settings=Settings(mock_mode=True), **kwargs)


def test_default_news_fetch_times_match_the_review_spec() -> None:
    assert DEFAULT_NEWS_FETCH_TIMES == ((8, 0), (12, 0), (15, 10), (17, 30), (18, 0), (18, 30))


def test_run_news_once_dispatches_on_a_trading_day() -> None:
    runner = _FakeRunner()
    scheduler = _scheduler(runner, is_trading_day=lambda _day: True)

    result = scheduler.run_news_once(_DAY)

    assert result.status == "completed"
    assert runner.news_calls == [_DAY]
    assert runner.review_calls == []


def test_run_news_once_skips_a_non_trading_day() -> None:
    runner = _FakeRunner()
    scheduler = _scheduler(runner, is_trading_day=lambda _day: False)

    result = scheduler.run_news_once(_DAY)

    assert result.status == "skipped"
    assert result.message == "not_a_trading_day"
    assert runner.news_calls == []


def test_run_news_once_skips_when_a_news_run_is_in_progress() -> None:
    runner = _FakeRunner()
    scheduler = _scheduler(runner, is_trading_day=lambda _day: True)

    scheduler._news_lock.acquire()
    try:
        result = scheduler.run_news_once(_DAY)
    finally:
        scheduler._news_lock.release()

    assert result.status == "skipped"
    assert "in_progress" in result.message
    assert runner.news_calls == []


def test_invalid_news_fetch_times_are_rejected() -> None:
    with pytest.raises(ValueError):
        _scheduler(_FakeRunner(), news_fetch_times=[(25, 0)])


def test_start_registers_the_review_and_each_news_checkpoint() -> None:
    runner = _FakeRunner()
    scheduler = _scheduler(
        runner, is_trading_day=lambda _day: True, news_fetch_times=[(8, 0), (15, 10)]
    )

    background = scheduler.start()
    try:
        job_ids = {job.id for job in background.get_jobs()}
    finally:
        scheduler.shutdown(wait=False)

    assert "daily_market_review" in job_ids
    assert "news_fetch_0800" in job_ids
    assert "news_fetch_1510" in job_ids
