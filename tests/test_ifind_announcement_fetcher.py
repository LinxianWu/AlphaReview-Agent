"""Tests for the verified iFind announcement fetcher (THS_ReportQuery)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from market_review.app.news import (
    IFindAnnouncementProvider,
    make_ifind_announcement_fetcher,
)
from market_review.app.news.models import NewsItem

_WINDOW_START = datetime(2026, 7, 20, 0, 0, tzinfo=UTC)
_WINDOW_END = datetime(2026, 7, 22, 16, 0, tzinfo=UTC)


class _FakeReportSdk:
    """Stand in for iFinDPy.THS_ReportQuery with the verified column contract."""

    def __init__(self, rows_by_code: dict[str, list[dict[str, Any]]]) -> None:
        self._rows_by_code = rows_by_code
        self.calls: list[tuple[str, str, str]] = []

    def THS_ReportQuery(self, thscode: str, param: str, output: str) -> Any:
        self.calls.append((thscode, param, output))
        return {"errorcode": 0, "errmsg": "", "data": self._rows_by_code.get(thscode, [])}


def _row(title: str, url: str, ctime: str, *, code: str = "600519.SH") -> dict[str, Any]:
    return {
        "thscode": code,
        "reportDate": ctime[:10],
        "reportTitle": title,
        "pdfURL": url,
        "ctime": ctime,
    }


def test_announcement_fetcher_maps_verified_rows_to_news_items() -> None:
    sdk = _FakeReportSdk(
        {
            "600519.SH": [
                _row("贵州茅台：重大事项公告", "http://ft.10jqka.com.cn/a/1", "2026-07-21 21:26:10"),
                # Outside the window -> dropped.
                _row("贵州茅台：旧公告", "http://ft.10jqka.com.cn/a/old", "2026-07-01 10:00:00"),
                # Missing URL -> dropped (never guessed).
                _row("无链接公告", "", "2026-07-21 09:00:00"),
            ]
        }
    )
    fetcher = make_ifind_announcement_fetcher(sdk, ["600519.SH"], timezone="UTC")

    items = fetcher(_WINDOW_START, _WINDOW_END)

    assert len(items) == 1
    item = items[0]
    assert isinstance(item, NewsItem)
    assert item.source_type == "ifind"
    assert item.category == "announcement"
    assert item.title == "贵州茅台：重大事项公告"
    assert item.source_url == "http://ft.10jqka.com.cn/a/1"
    assert item.related_codes == ["600519.SH"]
    assert item.credibility_score == 1.0
    # The verified output contract was requested verbatim.
    assert sdk.calls[0][2] == "thscode:Y,reportDate:Y,reportTitle:Y,pdfURL:Y,ctime:Y"


def test_announcement_fetcher_deduplicates_repeated_urls() -> None:
    sdk = _FakeReportSdk(
        {
            "600519.SH": [_row("公告A", "http://x/1", "2026-07-21 10:00:00")],
            "000001.SZ": [_row("公告A 转载", "http://x/1", "2026-07-21 11:00:00", code="000001.SZ")],
        }
    )
    fetcher = make_ifind_announcement_fetcher(sdk, ["600519.SH", "000001.SZ"], timezone="UTC")

    items = fetcher(_WINDOW_START, _WINDOW_END)

    assert len(items) == 1


def test_announcement_provider_is_real_once_a_fetcher_is_injected() -> None:
    sdk = _FakeReportSdk(
        {"600519.SH": [_row("贵州茅台：公告", "http://x/2", "2026-07-21 10:00:00")]}
    )
    fetcher = make_ifind_announcement_fetcher(sdk, ["600519.SH"], timezone="UTC")
    provider = IFindAnnouncementProvider(fetcher)

    assert provider.is_verified is True
    items = provider.fetch(_WINDOW_START, _WINDOW_END)
    assert len(items) == 1


def test_announcement_provider_fails_closed_without_a_fetcher() -> None:
    from market_review.app.exceptions import NewsProviderError

    provider = IFindAnnouncementProvider()

    assert provider.is_verified is False
    with pytest.raises(NewsProviderError):
        provider.fetch(_WINDOW_START, _WINDOW_END)
