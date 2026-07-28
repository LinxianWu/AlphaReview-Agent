"""Official-website and public-API news providers over a compliant HTTP core.

Both fetch *structured* endpoints (an official site's JSON feed, or a licensed public
news API) and map them onto the attributed :class:`NewsItem` model.  They deliberately
do NOT scrape arbitrary HTML article bodies, bypass logins/paywalls, or use proxy pools:
each request carries a descriptive User-Agent and a timeout, keeps only title/URL/time/
summary metadata, and skips any row without a parseable publish time (an item whose time
cannot be trusted must not enter a dated review).  Endpoints stay disabled until an
operator configures and verifies a real, permitted URL.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from ..exceptions import NewsProviderError
from .models import NewsItem, Region, SourceType
from .providers import make_news_id

logger = logging.getLogger("market_review.news.http")

__all__ = [
    "DEFAULT_FIELD_MAP",
    "JsonEndpointNewsProvider",
    "OfficialWebsiteNewsProvider",
    "PublicApiNewsProvider",
]

_USER_AGENT = "market-review/1.0 (+compliant metadata-only news reader)"

# Where to read each field from a decoded JSON row; override per endpoint.
DEFAULT_FIELD_MAP: dict[str, str] = {
    "title": "title",
    "url": "url",
    "published_at": "published_at",
    "summary": "summary",
}

JsonFetcher = Callable[[str], Any]


def _default_json_fetcher(timeout: float) -> JsonFetcher:
    def _fetch(url: str) -> Any:
        try:
            import httpx
        except ImportError as exc:  # pragma: no cover - httpx is a runtime dependency
            raise NewsProviderError("httpx is required for HTTP news providers") from exc
        try:
            response = httpx.get(
                url,
                timeout=timeout,
                headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
                follow_redirects=True,
            )
            response.raise_for_status()
            return response.json()
        except Exception as exc:  # Surface as an attributable provider failure.
            raise NewsProviderError(f"HTTP news fetch failed: {type(exc).__name__}") from exc

    return _fetch


def _dig(payload: Any, path: Sequence[str]) -> list[Any]:
    node: Any = payload
    for key in path:
        if isinstance(node, Mapping):
            node = node.get(key)
        else:
            return []
    if isinstance(node, list):
        return node
    return []


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d", "%Y%m%d"):
            try:
                return datetime.strptime(text, fmt).replace(tzinfo=UTC)
            except ValueError:
                continue
    return None


def _matches(
    item: NewsItem, categories: Sequence[str] | None, keywords: Sequence[str] | None
) -> bool:
    if categories and item.category not in set(categories):
        return False
    if keywords:
        haystack = f"{item.title}\n{item.summary or ''}".casefold()
        if not any(keyword.casefold() in haystack for keyword in keywords):
            return False
    return True


class JsonEndpointNewsProvider:
    """Fetch a JSON endpoint and map its rows onto attributed ``NewsItem`` objects."""

    def __init__(
        self,
        *,
        endpoint: str,
        source: str,
        source_type: SourceType,
        provider_name: str = "json_endpoint",
        region: Region = "other",
        category: str = "uncategorized",
        credibility_score: float = 0.9,
        items_path: Sequence[str] = (),
        field_map: Mapping[str, str] | None = None,
        timeout: float = 10.0,
        fetcher: JsonFetcher | None = None,
    ) -> None:
        if not endpoint.lower().startswith("https://"):
            raise ValueError("news endpoint must be an https:// URL")
        self.endpoint = endpoint
        self.source = source
        self.source_type = source_type
        self.provider_name = provider_name
        self.region = region
        self.category = category
        self.credibility_score = credibility_score
        self.items_path = tuple(items_path)
        self.field_map = {**DEFAULT_FIELD_MAP, **(field_map or {})}
        self._fetcher = fetcher or _default_json_fetcher(timeout)

    def fetch(
        self,
        start_time: datetime,
        end_time: datetime,
        categories: Sequence[str] | None = None,
        keywords: Sequence[str] | None = None,
    ) -> list[NewsItem]:
        payload = self._fetcher(self.endpoint)
        retrieved = datetime.now(UTC)
        items: list[NewsItem] = []
        seen: set[str] = set()
        for row in _dig(payload, self.items_path):
            if not isinstance(row, Mapping):
                continue
            title = str(row.get(self.field_map["title"], "") or "").strip()
            url = str(row.get(self.field_map["url"], "") or "").strip()
            published = _parse_dt(row.get(self.field_map["published_at"]))
            # No title/URL/time -> not attributable to a point on the review timeline.
            if not title or not url.lower().startswith(("http://", "https://")) or published is None:
                continue
            if not start_time <= published <= end_time or url in seen:
                continue
            seen.add(url)
            summary = str(row.get(self.field_map["summary"], "") or "").strip() or None
            item = NewsItem(
                id=make_news_id(url, title, published),
                provider=self.provider_name,
                source=self.source,
                source_type=self.source_type,
                title=title,
                summary=summary,
                source_url=url,
                published_at=published,
                retrieved_at=retrieved,
                region=self.region,
                category=self.category,
                credibility_score=self.credibility_score,
                raw_metadata={"endpoint": self.endpoint},
            )
            if _matches(item, categories, keywords):
                items.append(item)
        return items


class OfficialWebsiteNewsProvider(JsonEndpointNewsProvider):
    """An official government/central-bank/regulator JSON feed (top credibility tier)."""

    def __init__(self, *, endpoint: str, source: str, **kwargs: Any) -> None:
        kwargs.setdefault("credibility_score", 1.0)
        super().__init__(
            endpoint=endpoint,
            source=source,
            source_type="official",
            provider_name="official_website",
            **kwargs,
        )


class PublicApiNewsProvider(JsonEndpointNewsProvider):
    """A licensed/permitted public news API returning structured JSON."""

    def __init__(self, *, endpoint: str, source: str, **kwargs: Any) -> None:
        kwargs.setdefault("credibility_score", 0.85)
        super().__init__(
            endpoint=endpoint,
            source=source,
            source_type="public_api",
            provider_name="public_api",
            **kwargs,
        )
