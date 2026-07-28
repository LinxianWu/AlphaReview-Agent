"""Tests for the official-website / public-API JSON news providers."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from market_review.app.news import (
    NewsProvider,
    OfficialWebsiteNewsProvider,
    PublicApiNewsProvider,
)

_START = datetime(2026, 7, 21, 0, 0, tzinfo=UTC)
_END = datetime(2026, 7, 22, 23, 59, tzinfo=UTC)


def _payload() -> dict[str, Any]:
    return {
        "result": {
            "articles": [
                {
                    "title": "央行发布货币政策执行报告",
                    "url": "https://official.example/news/1",
                    "published_at": "2026-07-22T09:00:00+00:00",
                    "summary": "简要摘要",
                },
                # Out of window -> dropped.
                {
                    "title": "过期公告",
                    "url": "https://official.example/news/old",
                    "published_at": "2026-07-01T09:00:00+00:00",
                },
                # No parseable time -> dropped (never guessed onto the timeline).
                {"title": "无时间", "url": "https://official.example/news/x"},
                # No URL -> dropped.
                {"title": "无链接", "published_at": "2026-07-22T10:00:00+00:00"},
            ]
        }
    }


def _official(**kwargs: Any) -> OfficialWebsiteNewsProvider:
    return OfficialWebsiteNewsProvider(
        endpoint="https://official.example/api/news",
        source="Example Official Site",
        region="china",
        category="central_bank",
        items_path=("result", "articles"),
        fetcher=lambda _url: _payload(),
        **kwargs,
    )


def test_official_website_provider_maps_and_windows_json_rows() -> None:
    provider = _official()

    items = provider.fetch(_START, _END)

    assert len(items) == 1
    item = items[0]
    assert item.source_type == "official"
    assert item.credibility_score == 1.0
    assert item.title == "央行发布货币政策执行报告"
    assert item.source_url == "https://official.example/news/1"
    assert item.summary == "简要摘要"
    assert isinstance(provider, NewsProvider)


def test_public_api_provider_uses_its_tier_and_type() -> None:
    provider = PublicApiNewsProvider(
        endpoint="https://api.example/v1/news",
        source="Licensed Wire",
        items_path=("result", "articles"),
        fetcher=lambda _url: _payload(),
    )

    items = provider.fetch(_START, _END)

    assert len(items) == 1
    assert items[0].source_type == "public_api"
    assert items[0].credibility_score == 0.85


def test_category_and_keyword_filters_apply() -> None:
    provider = _official()

    assert provider.fetch(_START, _END, categories=["earnings"]) == []
    assert provider.fetch(_START, _END, keywords=["货币政策"])
    assert provider.fetch(_START, _END, keywords=["半导体"]) == []


def test_non_https_endpoint_is_rejected() -> None:
    with pytest.raises(ValueError):
        OfficialWebsiteNewsProvider(
            endpoint="http://insecure.example/news", source="X", fetcher=lambda _url: {}
        )
