"""News providers behind one Protocol, each honest about its source.

Real network/SDK providers never silently fall back to mock data: an iFind provider
without a verified fetcher raises rather than fabricating, and a failing RSS feed is
reported by the caller, not swapped for simulated items.  ``MockNewsProvider`` exists
only for tests and offline demos and stamps every item as simulated.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from hashlib import sha256
from typing import Protocol, runtime_checkable

from ..exceptions import NewsProviderError
from ..providers.news_rss import RssNewsItem, RssNewsProvider
from .models import NewsItem, Region, SourceType, title_hash

__all__ = [
    "IFindAnnouncementProvider",
    "IFindNewsProvider",
    "ManualNewsProvider",
    "MockNewsProvider",
    "NewsProvider",
    "RssNewsProviderAdapter",
    "make_news_id",
]


def make_news_id(source_url: str, title: str, published_at: datetime) -> str:
    digest = sha256(
        f"{source_url}\n{title_hash(title)}\n{published_at.isoformat()}".encode()
    ).hexdigest()
    return digest[:24]


def _matches(item: NewsItem, categories: Sequence[str] | None, keywords: Sequence[str] | None) -> bool:
    if categories and item.category not in set(categories):
        return False
    if keywords:
        haystack = f"{item.title}\n{item.summary or ''}".casefold()
        if not any(keyword.casefold() in haystack for keyword in keywords):
            return False
    return True


@runtime_checkable
class NewsProvider(Protocol):
    provider_name: str

    def fetch(
        self,
        start_time: datetime,
        end_time: datetime,
        categories: Sequence[str] | None = None,
        keywords: Sequence[str] | None = None,
    ) -> list[NewsItem]: ...


class RssNewsProviderAdapter:
    """Adapt the verified metadata-only RSS provider onto the rich ``NewsItem`` model."""

    provider_name = "rss"

    def __init__(
        self,
        rss_provider: RssNewsProvider,
        *,
        credibility_score: float = 0.75,
        default_region: Region = "other",
    ) -> None:
        self._rss = rss_provider
        self._credibility = credibility_score
        self._default_region = default_region

    def fetch(
        self,
        start_time: datetime,
        end_time: datetime,
        categories: Sequence[str] | None = None,
        keywords: Sequence[str] | None = None,
    ) -> list[NewsItem]:
        items = [self._convert(entry) for entry in self._rss.fetch(start_time, end_time)]
        return [item for item in items if _matches(item, categories, keywords)]

    def _convert(self, entry: RssNewsItem) -> NewsItem:
        region = _coerce_region(entry.region) or self._default_region
        return NewsItem(
            id=make_news_id(entry.original_url, entry.title, entry.published_at),
            provider=self.provider_name,
            source=entry.source,
            source_type="rss",
            title=entry.title,
            summary=entry.summary,
            source_url=entry.original_url,
            published_at=entry.published_at,
            retrieved_at=datetime.now(UTC),
            region=region,
            category=entry.category or "uncategorized",
            credibility_score=self._credibility,
            raw_metadata={"feed_url": entry.feed_url, "item_id": entry.item_id},
        )


class ManualNewsProvider:
    """Serve operator-entered items so a desk can inject a verified must-cover story."""

    provider_name = "manual"

    def __init__(self, items: Iterable[NewsItem]) -> None:
        self._items = tuple(items)

    def fetch(
        self,
        start_time: datetime,
        end_time: datetime,
        categories: Sequence[str] | None = None,
        keywords: Sequence[str] | None = None,
    ) -> list[NewsItem]:
        return [
            item
            for item in self._items
            if start_time <= item.published_at <= end_time and _matches(item, categories, keywords)
        ]


class _FailClosedIFindProvider:
    """Shared base: an iFind news/announcement source that refuses to guess.

    Until a fetcher validated against the live account is injected, ``fetch`` raises
    so the collector records an explicit failure instead of returning empty or
    (worse) mock data dressed up as real iFind output.
    """

    provider_name = "ifind"
    _capability = "iFind news/announcement"

    def __init__(
        self,
        fetcher: Callable[[datetime, datetime], list[NewsItem]] | None = None,
    ) -> None:
        self._fetcher = fetcher

    @property
    def is_verified(self) -> bool:
        return self._fetcher is not None

    def fetch(
        self,
        start_time: datetime,
        end_time: datetime,
        categories: Sequence[str] | None = None,
        keywords: Sequence[str] | None = None,
    ) -> list[NewsItem]:
        if self._fetcher is None:
            raise NewsProviderError(
                f"{self._capability} 接口尚未在真实iFind环境验证，未启用；不得回退到Mock"
            )
        items = self._fetcher(start_time, end_time)
        return [item for item in items if _matches(item, categories, keywords)]


class IFindNewsProvider(_FailClosedIFindProvider):
    provider_name = "ifind_news"
    _capability = "iFind 财经资讯/新闻事件"


class IFindAnnouncementProvider(_FailClosedIFindProvider):
    provider_name = "ifind_announcement"
    _capability = "iFind 上市公司公告"


class MockNewsProvider:
    """Deterministic, clearly-simulated items for tests and offline demos."""

    provider_name = "mock"

    def __init__(self, *, source_type: SourceType = "official") -> None:
        self._source_type = source_type

    def fetch(
        self,
        start_time: datetime,
        end_time: datetime,
        categories: Sequence[str] | None = None,
        keywords: Sequence[str] | None = None,
    ) -> list[NewsItem]:
        published = start_time
        item = NewsItem(
            id=make_news_id("https://example.invalid/mock", "模拟新闻", published),
            provider=self.provider_name,
            source="Mock News Provider (simulated)",
            source_type=self._source_type,
            title="【模拟新闻】离线演示条目（非真实新闻）",
            summary="此条目为离线 Mock 数据，仅用于验证采集、归档与展示，不代表真实新闻或投资判断。",
            source_url=f"https://example.invalid/mock/{published.date().isoformat()}",
            published_at=published,
            retrieved_at=datetime.now(UTC),
            region="china",
            category="mock",
            credibility_score=0.0,
            raw_metadata={"simulated": True},
        )
        return [item] if _matches(item, categories, keywords) else []


_REGION_ALIASES: dict[str, Region] = {
    "cn": "china",
    "china": "china",
    "hk": "hong_kong",
    "hong_kong": "hong_kong",
    "us": "united_states",
    "united_states": "united_states",
    "eu": "europe",
    "europe": "europe",
    "jp": "japan",
    "japan": "japan",
    "global": "global",
}


def _coerce_region(value: str | None) -> Region | None:
    if not value:
        return None
    return _REGION_ALIASES.get(value.strip().lower())
