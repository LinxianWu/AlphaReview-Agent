"""Offline tests for news source config and the provider layer."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from market_review.app.exceptions import ConfigurationError, NewsProviderError
from market_review.app.news import (
    IFindNewsProvider,
    ManualNewsProvider,
    MockNewsProvider,
    NewsItem,
    NewsSourceConfig,
    RssNewsProviderAdapter,
    load_news_sources,
    make_news_id,
    parse_news_sources,
)
from market_review.app.providers.news_rss import RssNewsItem

_START = datetime(2026, 7, 22, 0, 0, tzinfo=UTC)
_END = datetime(2026, 7, 22, 23, 59, tzinfo=UTC)


def _news(**overrides: Any) -> NewsItem:
    payload: dict[str, Any] = {
        "id": "x",
        "provider": "manual",
        "source": "s",
        "source_type": "manual",
        "title": "标题",
        "source_url": "https://x.com/a",
        "published_at": datetime(2026, 7, 22, 9, tzinfo=UTC),
        "retrieved_at": datetime(2026, 7, 22, 18, tzinfo=UTC),
    }
    payload.update(overrides)
    return NewsItem(**payload)


# --- source config --------------------------------------------------------------


def _source_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "stats",
        "name": "国家统计局",
        "provider": "rss",
        "base_url": "https://www.stats.gov.cn/f.xml",
        "enabled": True,
        "region": "china",
        "credibility_tier": "official_government",
        "categories": ["macro_data"],
    }
    row.update(overrides)
    return row


def test_parse_sources_valid_and_source_type_property() -> None:
    configs = parse_news_sources({"sources": [_source_row()]})
    assert len(configs) == 1
    assert configs[0].provider == "rss"
    assert configs[0].source_type == "rss"
    assert configs[0].requires_network is True


def test_parse_sources_rejects_duplicates_and_missing_base_url() -> None:
    with pytest.raises(ConfigurationError, match="duplicate"):
        parse_news_sources({"sources": [_source_row(), _source_row()]})
    with pytest.raises(ConfigurationError, match="requires a base_url"):
        parse_news_sources({"sources": [_source_row(base_url=None)]})


def test_parse_sources_rejects_non_https_base_url() -> None:
    with pytest.raises(ConfigurationError):
        parse_news_sources({"sources": [_source_row(base_url="http://insecure.example/f.xml")]})


def test_ifind_source_is_valid_without_base_url() -> None:
    configs = parse_news_sources(
        {"sources": [{"id": "ann", "name": "公告", "provider": "ifind_announcement"}]}
    )
    assert configs[0].source_type == "ifind"
    assert configs[0].requires_network is False
    assert configs[0].enabled is False  # disabled by default until verified


def test_load_news_sources_from_json_file(tmp_path: Path) -> None:
    path = tmp_path / "news_sources.json"
    path.write_text(json.dumps({"sources": [_source_row()]}), encoding="utf-8")
    configs = load_news_sources(path)
    assert isinstance(configs[0], NewsSourceConfig)
    assert configs[0].id == "stats"


# --- providers ------------------------------------------------------------------


def test_make_news_id_is_deterministic() -> None:
    published = datetime(2026, 7, 22, 9, tzinfo=UTC)
    assert make_news_id("https://x/a", "标题", published) == make_news_id(
        "https://x/a", "标题", published
    )


def test_mock_provider_marks_items_simulated() -> None:
    items = MockNewsProvider().fetch(_START, _END)
    assert len(items) == 1
    assert items[0].credibility_score == 0.0
    assert items[0].raw_metadata.get("simulated") is True


def test_manual_provider_filters_window_and_keywords() -> None:
    inside = _news(id="a", title="央行降准", published_at=datetime(2026, 7, 22, 10, tzinfo=UTC))
    outside = _news(
        id="b", title="旧闻", published_at=datetime(2026, 7, 20, 10, tzinfo=UTC), source_url="https://x/b"
    )
    provider = ManualNewsProvider([inside, outside])

    windowed = provider.fetch(_START, _END)
    assert [item.id for item in windowed] == ["a"]
    assert provider.fetch(_START, _END, keywords=["降准"]) == [inside]
    assert provider.fetch(_START, _END, keywords=["半导体"]) == []


def test_ifind_provider_is_fail_closed_without_fetcher() -> None:
    provider = IFindNewsProvider()
    assert provider.is_verified is False
    with pytest.raises(NewsProviderError, match="未在真实iFind环境验证"):
        provider.fetch(_START, _END)


def test_ifind_provider_uses_injected_verified_fetcher() -> None:
    item = _news(id="v", provider="ifind_news", source_type="ifind")

    def _fetcher(start: datetime, end: datetime) -> list[NewsItem]:
        return [item]

    provider = IFindNewsProvider(fetcher=_fetcher)
    assert provider.is_verified is True
    assert provider.fetch(_START, _END) == [item]


def test_rss_adapter_converts_to_rich_news_item() -> None:
    entry = RssNewsItem(
        title="美联储维持利率不变",
        source="Federal Reserve Board",
        published_at=datetime(2026, 7, 22, 12, tzinfo=UTC),
        original_url="https://federalreserve.gov/a",
        summary="摘要",
        feed_url="https://federalreserve.gov/feed",
        item_id="g1",
        category="central_bank",
        region="US",
    )

    class _StubRss:
        def fetch(self, start: datetime, end: datetime) -> list[RssNewsItem]:
            return [entry]

    adapter = RssNewsProviderAdapter(_StubRss(), credibility_score=0.95)  # type: ignore[arg-type]
    items = adapter.fetch(_START, _END)

    assert len(items) == 1
    assert items[0].source_type == "rss"
    assert items[0].region == "united_states"
    assert items[0].credibility_score == 0.95
    assert items[0].category == "central_bank"
    # category/keyword filters still apply after conversion.
    assert adapter.fetch(_START, _END, categories=["other"]) == []
