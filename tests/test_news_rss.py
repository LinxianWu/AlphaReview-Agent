"""Offline tests for the metadata-only RSS/Atom news provider."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from market_review.app.exceptions import NewsProviderError
from market_review.app.providers.news_rss import (
    RssFeedSource,
    RssNewsProvider,
    load_rss_feed_sources,
)


def test_rss_provider_filters_window_and_preserves_attributed_metadata() -> None:
    requests: list[httpx.Request] = []
    payload = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Market &amp;nbsp; update</title>
        <link>https://news.example.test/story-1</link>
        <pubDate>Mon, 08 Jan 2024 09:30:00 +0800</pubDate>
        <description><![CDATA[<p>Short <strong>feed</strong> summary.</p>]]></description>
        <guid>story-1</guid>
      </item>
      <item>
        <title>Too old</title>
        <link>https://news.example.test/old</link>
        <pubDate>Sun, 07 Jan 2024 09:30:00 +0800</pubDate>
      </item>
      <item>
        <title>Missing timestamp is not invented</title>
        <link>https://news.example.test/missing-time</link>
      </item>
    </channel></rss>"""

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text=payload, request=request)

    provider = RssNewsProvider(
        [RssFeedSource(source="Unit Wire", url="https://feeds.example.test/rss")],
        transport=httpx.MockTransport(handler),
    )
    items = provider.fetch(
        datetime(2024, 1, 8, 0, 0, tzinfo=UTC),
        datetime(2024, 1, 8, 23, 59, tzinfo=UTC),
    )

    assert len(requests) == 1
    assert requests[0].headers["accept"].startswith("application/atom+xml")
    assert requests[0].headers["accept-encoding"] == "identity"
    assert len(items) == 1
    item = items[0]
    assert item.title == "Market update"
    assert item.source == "Unit Wire"
    assert item.published_at == datetime(2024, 1, 8, 1, 30, tzinfo=UTC)
    assert item.original_url == "https://news.example.test/story-1"
    assert item.summary == "Short feed summary."
    assert item.item_id == "story-1"
    assert item.to_dict()["original_url"] == item.original_url


def test_rss_source_loader_retains_operator_metadata(tmp_path: Path) -> None:
    config_path = tmp_path / "sources.json"
    config_path.write_text(
        '{"sources":[{"source":"Unit Wire","url":"https://feeds.example.test/rss",'
        '"category":"macro","region":"CN"}]}',
        encoding="utf-8",
    )

    sources = load_rss_feed_sources(config_path)

    assert sources == (
        RssFeedSource(
            source="Unit Wire",
            url="https://feeds.example.test/rss",
            category="macro",
            region="CN",
        ),
    )


def test_versioned_default_sources_include_chinese_financial_media_and_public_institutions() -> None:
    source_path = Path(__file__).resolve().parents[1] / "config" / "news_sources.json"
    sources = load_rss_feed_sources(source_path)

    assert [source.source for source in sources] == [
        "国家统计局数据发布",
        "国家统计局数据解读",
        "人民网财经（中文财经媒体）",
        "中文财经媒体聚合（证券时报、中国证券报、上海证券报）",
        "Federal Reserve Board",
        "European Central Bank",
        "U.S. Securities and Exchange Commission",
    ]


def test_atom_provider_supports_injected_client_and_relative_original_urls() -> None:
    payload = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>tag:example.test,2024:entry-1</id>
        <title>Atom entry</title>
        <link rel="alternate" href="/article/1" />
        <updated>2024-01-08T10:00:00Z</updated>
        <summary>Atom supplied summary</summary>
      </entry>
    </feed>"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=payload, request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        provider = RssNewsProvider(
            [RssFeedSource(source="Atom Wire", url="https://feeds.example.test/atom")],
            client=client,
        )
        items = provider.collect(
            datetime(2024, 1, 8, 9, 59, tzinfo=UTC),
            datetime(2024, 1, 8, 10, 0, tzinfo=UTC),
        )

        assert client.is_closed is False
        assert len(items) == 1
        assert items[0].original_url == "https://feeds.example.test/article/1"
        assert items[0].published_at == datetime(2024, 1, 8, 10, 0, tzinfo=UTC)
        assert items[0].summary == "Atom supplied summary"
    finally:
        client.close()


def test_rss_provider_does_not_fabricate_items_without_sources_or_valid_entries() -> None:
    provider = RssNewsProvider(
        [], transport=httpx.MockTransport(lambda _: pytest.fail("no request"))
    )
    assert (
        provider.fetch(
            datetime(2024, 1, 8, 0, 0, tzinfo=UTC),
            datetime(2024, 1, 8, 23, 59, tzinfo=UTC),
        )
        == []
    )


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (b"<rss><channel><item></rss>", "could not be parsed"),
        (b"<!DOCTYPE x [ <!ENTITY y 'z'> ]><rss></rss>", "uses XML entities"),
    ],
)
def test_rss_provider_surfaces_feed_errors_without_fabricating_results(
    payload: bytes, message: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=payload, request=request)

    provider = RssNewsProvider(
        [RssFeedSource(source="Unit Wire", url="https://feeds.example.test/rss")],
        transport=httpx.MockTransport(handler),
        max_retries=0,
    )
    with pytest.raises(NewsProviderError, match=message):
        provider.fetch(
            datetime(2024, 1, 8, 0, 0, tzinfo=UTC),
            datetime(2024, 1, 8, 23, 59, tzinfo=UTC),
        )


def test_rss_provider_surfaces_http_errors_and_rejects_ambiguous_windows() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, request=request)

    provider = RssNewsProvider(
        [RssFeedSource(source="Unit Wire", url="https://feeds.example.test/rss")],
        transport=httpx.MockTransport(handler),
        max_retries=0,
    )
    with pytest.raises(NewsProviderError, match="request failed"):
        provider.fetch(
            datetime(2024, 1, 8, 0, 0, tzinfo=UTC),
            datetime(2024, 1, 8, 23, 59, tzinfo=UTC),
        )
    with pytest.raises(ValueError, match="timezone-aware"):
        provider.fetch(
            datetime(2024, 1, 8, 0, 0),
            datetime(2024, 1, 8, 23, 59, tzinfo=UTC),
        )


def test_rss_provider_can_keep_attributed_items_when_one_source_is_unavailable() -> None:
    payload = """<?xml version="1.0"?><rss><channel><item>
      <title>Available item</title><link>https://news.example.test/available</link>
      <pubDate>Mon, 08 Jan 2024 09:30:00 +0000</pubDate>
    </item></channel></rss>"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "failed.example.test":
            return httpx.Response(503, request=request)
        return httpx.Response(200, text=payload, request=request)

    provider = RssNewsProvider(
        [
            RssFeedSource(source="Failed Wire", url="https://failed.example.test/rss"),
            RssFeedSource(source="Available Wire", url="https://available.example.test/rss"),
        ],
        transport=httpx.MockTransport(handler),
        allow_partial_sources=True,
        max_retries=0,
    )

    items = provider.fetch(
        datetime(2024, 1, 8, 0, 0, tzinfo=UTC),
        datetime(2024, 1, 8, 23, 59, tzinfo=UTC),
    )

    assert [item.source for item in items] == ["Available Wire"]
    assert provider.last_failures == ({"source": "Failed Wire", "error_type": "NewsProviderError"},)


def test_rss_provider_does_not_mislabel_an_empty_reachable_feed_as_all_failed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "failed.example.test":
            return httpx.Response(503, request=request)
        return httpx.Response(200, text="<rss><channel /></rss>", request=request)

    provider = RssNewsProvider(
        [
            RssFeedSource(source="Failed Wire", url="https://failed.example.test/rss"),
            RssFeedSource(source="Empty Wire", url="https://empty.example.test/rss"),
        ],
        transport=httpx.MockTransport(handler),
        allow_partial_sources=True,
        max_retries=0,
    )

    assert provider.fetch(
        datetime(2024, 1, 8, 0, 0, tzinfo=UTC),
        datetime(2024, 1, 8, 23, 59, tzinfo=UTC),
    ) == []
    assert provider.last_failures == ({"source": "Failed Wire", "error_type": "NewsProviderError"},)


def test_rss_provider_retries_transient_reads_with_identity_encoding() -> None:
    requests: list[httpx.Request] = []
    sleeps: list[float] = []
    payload = """<?xml version="1.0"?><rss><channel><item>
      <title>Recovered feed item</title><link>https://news.example.test/recovered</link>
      <pubDate>Mon, 08 Jan 2024 09:30:00 +0000</pubDate>
    </item></channel></rss>"""

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            raise httpx.ReadError("incomplete read", request=request)
        return httpx.Response(200, text=payload, request=request)

    provider = RssNewsProvider(
        [RssFeedSource(source="Unit Wire", url="https://feeds.example.test/rss")],
        transport=httpx.MockTransport(handler),
        max_retries=1,
        sleep=sleeps.append,
    )

    items = provider.fetch(
        datetime(2024, 1, 8, 0, 0, tzinfo=UTC),
        datetime(2024, 1, 8, 23, 59, tzinfo=UTC),
    )

    assert len(items) == 1
    assert len(requests) == 2
    assert all(request.headers["accept-encoding"] == "identity" for request in requests)
    assert sleeps == [1]
