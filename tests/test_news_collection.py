"""Tests for the news collection orchestrator (fetch -> dedup -> match -> score)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from market_review.app.exceptions import NewsProviderError
from market_review.app.news import (
    NewsCollectionService,
    NewsItem,
    build_keyword_set,
)

_WINDOW_START = datetime(2026, 7, 22, 0, 0, tzinfo=UTC)
_WINDOW_END = datetime(2026, 7, 22, 23, 59, tzinfo=UTC)


def _item(
    item_id: str,
    title: str,
    url: str,
    *,
    source_type: str = "official",
    category: str = "uncategorized",
    credibility: float = 0.9,
    summary: str = "",
) -> NewsItem:
    return NewsItem(
        id=item_id,
        provider="test",
        source="Test Source",
        source_type=source_type,  # type: ignore[arg-type]
        title=title,
        summary=summary,
        source_url=url,
        published_at=datetime(2026, 7, 22, 9, 0, tzinfo=UTC),
        retrieved_at=datetime(2026, 7, 22, 10, 0, tzinfo=UTC),
        region="china",
        category=category,
        credibility_score=credibility,
    )


class _StaticProvider:
    def __init__(self, name: str, items: Sequence[NewsItem]) -> None:
        self.provider_name = name
        self._items = list(items)

    def fetch(
        self,
        start_time: datetime,
        end_time: datetime,
        categories: Sequence[str] | None = None,
        keywords: Sequence[str] | None = None,
    ) -> list[NewsItem]:
        return list(self._items)


class _FailingProvider:
    provider_name = "boom"

    def fetch(
        self,
        start_time: datetime,
        end_time: datetime,
        categories: Sequence[str] | None = None,
        keywords: Sequence[str] | None = None,
    ) -> list[NewsItem]:
        raise NewsProviderError("provider is unreachable")


_SEMI_KEYWORDS = build_keyword_set(
    code="801080",
    name="半导体",
    constituent_names=["中芯国际"],
)


def test_collect_dedups_scores_and_matches_sectors() -> None:
    duplicate_url = "https://official.example/news/semi?utm_source=x"
    items = [
        _item("a1", "半导体行业景气度回升，中芯国际扩产", duplicate_url, category="macro_analysis"),
        # Same canonical URL (tracking param stripped) -> collapsed as a duplicate.
        _item("a2", "半导体行业景气度回升 中芯国际扩产 — 来源", "https://official.example/news/semi"),
        _item("b1", "港口吞吐量数据发布", "https://official.example/news/port"),
    ]
    service = NewsCollectionService()

    result = service.collect(
        [_StaticProvider("official", items)],
        [_SEMI_KEYWORDS],
        window_start=_WINDOW_START,
        window_end=_WINDOW_END,
    )

    # Two of the three fetched items are the same event -> one primary survives.
    assert result.provenance["fetched_items"] == 3
    assert result.provenance["deduplicated_items"] == 2
    assert result.provenance["duplicate_count"] == 1
    # The semiconductor headline matches the sector via keyword + constituent name.
    semi_matches = [m for m in result.matches if m.sector_code == "801080"]
    assert semi_matches, "expected the semiconductor headline to match its sector"
    assert semi_matches[0].relevance_score > 0.0
    # Scoring ran: the matched, confirmed item carries positive importance.
    scored = {item.id: item for item in result.items}
    primary = scored.get("a1") or scored.get("a2")
    assert primary is not None
    assert primary.importance_score > 0.0
    assert result.is_valid


def test_collect_reports_all_providers_failing() -> None:
    service = NewsCollectionService()

    result = service.collect(
        [_FailingProvider()],
        [_SEMI_KEYWORDS],
        window_start=_WINDOW_START,
        window_end=_WINDOW_END,
    )

    assert result.items == []
    assert result.is_valid is False
    codes = {issue["code"] for issue in result.quality["issues"]}
    assert "news_collection_failed" in codes
    assert result.provenance["failed_providers"][0]["provider"] == "boom"


def test_collect_keeps_reachable_sources_on_partial_failure() -> None:
    good = _StaticProvider(
        "official",
        [_item("c1", "央行开展逆回购操作", "https://official.example/news/omo", category="central_bank")],
    )
    service = NewsCollectionService()

    result = service.collect(
        [good, _FailingProvider()],
        [_SEMI_KEYWORDS],
        window_start=_WINDOW_START,
        window_end=_WINDOW_END,
    )

    assert result.is_valid is True
    assert len(result.items) == 1
    codes = {issue["code"] for issue in result.quality["issues"]}
    assert "news_source_partial_failure" in codes
    assert len(result.provenance["failed_providers"]) == 1


def test_collect_marks_missing_sources_invalid() -> None:
    service = NewsCollectionService()

    result = service.collect(
        [],
        [_SEMI_KEYWORDS],
        window_start=_WINDOW_START,
        window_end=_WINDOW_END,
    )

    assert result.is_valid is False
    codes = {issue["code"] for issue in result.quality["issues"]}
    assert "news_no_sources" in codes
