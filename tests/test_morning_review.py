"""Tests for the 07:30 Beijing-time review date and US-session rules."""

from __future__ import annotations

from datetime import date
from typing import Any

from market_review.app.pipeline import DailyReviewPipeline
from scripts.run_morning_review import resolve_prior_cn_trading_day


class _CalendarProvider:
    def __init__(self, calendars: dict[str, list[date]]) -> None:
        self.calendars = calendars

    def get_trading_calendar(self, _start: date, _end: date, market: str) -> list[date]:
        return self.calendars[market]


def test_morning_runner_uses_previous_cn_session_only_on_a_cn_trading_day() -> None:
    provider = _CalendarProvider(
        {"CN": [date(2026, 7, 24), date(2026, 7, 27), date(2026, 7, 28)]}
    )

    assert resolve_prior_cn_trading_day(provider, date(2026, 7, 28)) == date(2026, 7, 27)
    assert resolve_prior_cn_trading_day(provider, date(2026, 7, 26)) is None


def test_close_time_and_morning_runs_have_different_verified_us_cutoffs() -> None:
    provider: Any = _CalendarProvider(
        # A delayed vendor calendar does not yet expose the same-date US
        # session, but the 07:30 runner must still request and validate it.
        {"US": [date(2026, 7, 24)]}
    )

    assert DailyReviewPipeline._latest_completed_overseas_session(
        provider, date(2026, 7, 27)
    ) == date(2026, 7, 24)
    assert DailyReviewPipeline._latest_completed_overseas_session(
        provider, date(2026, 7, 27), include_review_date=True
    ) == date(2026, 7, 27)


def test_morning_us_cutoff_does_not_depend_on_vendor_calendar_availability() -> None:
    class _BrokenCalendarProvider:
        def get_trading_calendar(self, _start: date, _end: date, _market: str) -> list[date]:
            raise RuntimeError("calendar unavailable")

    assert DailyReviewPipeline._latest_completed_overseas_session(
        _BrokenCalendarProvider(), date(2026, 7, 27), include_review_date=True
    ) == date(2026, 7, 27)

    # A normal close-time report remains conservative when the calendar is
    # unavailable because the same-date US session is still trading.
    assert DailyReviewPipeline._latest_completed_overseas_session(
        _BrokenCalendarProvider(), date(2026, 7, 27)
    ) == date(2026, 7, 24)
