"""A metadata-only, attribution-preserving RSS/Atom news provider.

The provider fetches configured syndication feeds only.  It never follows an
article URL, downloads an article body, or synthesises news when no feed is
configured.  Feed entries are intentionally reduced to the metadata needed by
the review pipeline: title, declared source, publication time, original URL,
and a short feed-supplied summary.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path
from urllib.parse import urljoin, urlparse
from xml.etree import ElementTree as ET

import httpx

from ..exceptions import NewsProviderError

_ACCEPT_HEADER = "application/atom+xml, application/rss+xml, application/xml, text/xml;q=0.9"
_REQUEST_HEADERS = {"Accept": _ACCEPT_HEADER, "Accept-Encoding": "identity"}
_UNSAFE_XML_DECLARATION = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_WHITESPACE = re.compile(r"\s+")
_HTML_TAG = re.compile(r"<[^>]*>")


@dataclass(frozen=True, slots=True)
class RssFeedSource:
    """A named public RSS or Atom endpoint supplied by an operator."""

    source: str
    url: str
    category: str | None = None
    region: str | None = None

    def __post_init__(self) -> None:
        if not self.source.strip():
            raise ValueError("RSS/Atom source name must be non-empty")
        parsed = urlparse(self.url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("RSS/Atom source URL must be an absolute HTTP(S) URL")
        if parsed.username or parsed.password:
            raise ValueError("RSS/Atom source URL must not contain credentials")


def load_rss_feed_sources(path: str | Path) -> tuple[RssFeedSource, ...]:
    """Load operator-curated RSS/Atom source metadata from a small JSON file."""

    source_path = Path(path)
    try:
        payload = json.loads(source_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise NewsProviderError(
            f"RSS/Atom source configuration is unavailable: {source_path}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise NewsProviderError(
            f"RSS/Atom source configuration is invalid JSON: {source_path}"
        ) from exc
    if not isinstance(payload, Mapping) or not isinstance(payload.get("sources"), list):
        raise NewsProviderError("RSS/Atom source configuration must contain a sources list")
    sources: list[RssFeedSource] = []
    for position, row in enumerate(payload["sources"], start=1):
        if not isinstance(row, Mapping):
            raise NewsProviderError(f"RSS/Atom source entry {position} must be an object")
        try:
            sources.append(
                RssFeedSource(
                    source=str(row.get("source") or ""),
                    url=str(row.get("url") or ""),
                    category=str(row["category"]) if row.get("category") else None,
                    region=str(row["region"]) if row.get("region") else None,
                )
            )
        except ValueError as exc:
            raise NewsProviderError(f"RSS/Atom source entry {position} is invalid") from exc
    return tuple(sources)


@dataclass(frozen=True, slots=True)
class RssNewsItem:
    """A feed-derived news item suitable for later ``NewsService`` normalization."""

    title: str
    source: str
    published_at: datetime
    original_url: str
    summary: str | None
    feed_url: str
    item_id: str | None = None
    category: str | None = None
    region: str | None = None

    def to_dict(self) -> dict[str, str | None]:
        """Return stable field names understood by the existing news normalizer."""
        return {
            "title": self.title,
            "source": self.source,
            "published_at": self.published_at.isoformat(),
            "url": self.original_url,
            "original_url": self.original_url,
            "summary": self.summary,
            "feed_url": self.feed_url,
            "item_id": self.item_id,
            "category": self.category,
            "region": self.region,
        }


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _text(element: ET.Element | None) -> str | None:
    if element is None:
        return None
    value = "".join(element.itertext()).strip()
    return value or None


def _child_text(entry: ET.Element, *names: str) -> str | None:
    accepted = {name.lower() for name in names}
    for child in entry:
        if _local_name(child.tag) in accepted:
            value = _text(child)
            if value:
                return value
    return None


def _short_text(value: str | None, *, limit: int) -> str | None:
    if not value:
        return None
    plain = _WHITESPACE.sub(" ", unescape(_HTML_TAG.sub(" ", value))).strip()
    if not plain:
        return None
    if len(plain) <= limit:
        return plain
    return f"{plain[: max(0, limit - 1)].rstrip()}…"


def _parse_published_at(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _entry_url(entry: ET.Element, *, feed_url: str) -> str | None:
    fallback: str | None = None
    for child in entry:
        if _local_name(child.tag) != "link":
            continue
        candidate = (child.get("href") or _text(child) or "").strip()
        if not candidate:
            continue
        resolved = urljoin(feed_url, candidate)
        parsed = urlparse(resolved)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            continue
        if (child.get("rel") or "alternate").lower() == "alternate":
            return resolved
        fallback = fallback or resolved
    return fallback


def _entry_elements(root: ET.Element) -> list[ET.Element]:
    root_name = _local_name(root.tag)
    if root_name == "feed":
        return [item for item in root if _local_name(item.tag) == "entry"]
    if root_name in {"rss", "rdf"}:
        return [item for item in root.iter() if _local_name(item.tag) == "item"]
    raise NewsProviderError("RSS/Atom response has an unsupported root element")


class RssNewsProvider:
    """Fetch configured RSS/Atom feeds and return only eligible feed metadata.

    ``fetch`` uses an inclusive UTC time window.  Inputs must be timezone-aware
    datetimes, so filtering never silently depends on the host machine timezone.
    Passing no sources returns ``[]`` and does not issue a network request.
    """

    is_mock = False

    def __init__(
        self,
        sources: Iterable[RssFeedSource],
        *,
        client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout_seconds: float = 10.0,
        max_retries: int = 2,
        summary_max_chars: int = 500,
        allow_partial_sources: bool = False,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if client is not None and transport is not None:
            raise ValueError("provide either an httpx client or a transport, not both")
        if timeout_seconds <= 0:
            raise ValueError("RSS/Atom timeout_seconds must be positive")
        if max_retries < 0:
            raise ValueError("RSS/Atom max_retries must be non-negative")
        if summary_max_chars < 1:
            raise ValueError("RSS/Atom summary_max_chars must be at least 1")
        self._sources = tuple(sources)
        self._client = client
        self._transport = transport
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._summary_max_chars = summary_max_chars
        self._allow_partial_sources = allow_partial_sources
        self._sleep = sleep
        self._last_failures: tuple[dict[str, str], ...] = ()

    @property
    def last_failures(self) -> tuple[dict[str, str], ...]:
        """Return redaction-safe metadata for sources skipped in the last fetch."""

        return self._last_failures

    @property
    def source_count(self) -> int:
        """Number of configured feeds, without exposing their URLs in diagnostics."""

        return len(self._sources)

    def _client_for_request(self) -> tuple[httpx.Client, bool]:
        if self._client is not None:
            return self._client, False
        return (
            httpx.Client(
                transport=self._transport,
                timeout=httpx.Timeout(self._timeout_seconds),
                follow_redirects=True,
                headers={**_REQUEST_HEADERS, "User-Agent": "market-review-rss/0.1"},
            ),
            True,
        )

    def _download(self, client: httpx.Client, source: RssFeedSource) -> bytes:
        last_error: httpx.HTTPError | None = None
        for attempt in range(self._max_retries + 1):
            try:
                # Some public feeds have intermittently failed while streaming a
                # compressed response. Explicit identity encoding keeps this
                # metadata-only collector conservative and easier to diagnose.
                response = client.get(source.url, headers=_REQUEST_HEADERS)
                response.raise_for_status()
                return response.content
            except httpx.HTTPError as exc:
                last_error = exc
                status_code = (
                    exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                )
                retryable = (
                    status_code is None
                    or status_code == 408
                    or status_code == 429
                    or status_code >= 500
                )
                if not retryable or attempt >= self._max_retries:
                    break
                self._sleep(2**attempt)
        raise NewsProviderError(
            f"RSS/Atom request failed for source {source.source!r}"
        ) from last_error

    def _parse_source(
        self,
        source: RssFeedSource,
        payload: bytes,
        *,
        start_at: datetime,
        end_at: datetime,
    ) -> list[RssNewsItem]:
        if _UNSAFE_XML_DECLARATION.search(payload.decode("utf-8", errors="ignore")):
            raise NewsProviderError(
                f"RSS/Atom response for source {source.source!r} uses XML entities"
            )
        try:
            root = ET.fromstring(payload)
        except ET.ParseError as exc:
            raise NewsProviderError(
                f"RSS/Atom response for source {source.source!r} could not be parsed"
            ) from exc

        items: list[RssNewsItem] = []
        seen: set[tuple[str, str, datetime]] = set()
        for entry in _entry_elements(root):
            title = _short_text(_child_text(entry, "title"), limit=self._summary_max_chars)
            original_url = _entry_url(entry, feed_url=source.url)
            published_at = _parse_published_at(
                _child_text(entry, "published", "updated", "pubdate", "date")
            )
            if not title or not original_url or published_at is None:
                continue
            if not start_at <= published_at <= end_at:
                continue
            key = (source.source, original_url, published_at)
            if key in seen:
                continue
            seen.add(key)
            items.append(
                RssNewsItem(
                    title=title,
                    source=source.source,
                    published_at=published_at,
                    original_url=original_url,
                    summary=_short_text(
                        _child_text(entry, "summary", "description"),
                        limit=self._summary_max_chars,
                    ),
                    feed_url=source.url,
                    item_id=_child_text(entry, "guid", "id"),
                    category=source.category,
                    region=source.region,
                )
            )
        return items

    @staticmethod
    def _window_bound(value: datetime, *, name: str) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"RSS/Atom {name} must be timezone-aware")
        return value.astimezone(UTC)

    def fetch(self, start_at: datetime, end_at: datetime) -> list[RssNewsItem]:
        """Return feed entries within the inclusive ``[start_at, end_at]`` window."""
        start = self._window_bound(start_at, name="start_at")
        end = self._window_bound(end_at, name="end_at")
        if start > end:
            raise ValueError("RSS/Atom start_at must not be after end_at")
        if not self._sources:
            return []

        client, close_client = self._client_for_request()
        items: list[RssNewsItem] = []
        failures: list[dict[str, str]] = []
        successful_sources = 0
        try:
            for source in self._sources:
                try:
                    items.extend(
                        self._parse_source(
                            source,
                            self._download(client, source),
                            start_at=start,
                            end_at=end,
                        )
                    )
                    successful_sources += 1
                except NewsProviderError as exc:
                    if not self._allow_partial_sources:
                        raise
                    failures.append({"source": source.source, "error_type": type(exc).__name__})
        finally:
            if close_client:
                client.close()
        self._last_failures = tuple(failures)
        if failures and successful_sources == 0:
            raise NewsProviderError("all configured RSS/Atom sources failed")
        return sorted(
            items,
            key=lambda item: (item.published_at, item.source, item.title, item.original_url),
            reverse=True,
        )

    collect = fetch
