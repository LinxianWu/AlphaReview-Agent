"""Orchestrate the news subsystem: fetch -> dedup -> match -> score -> report.

This is the single entry point a caller (the daily pipeline, a scheduled fetch job,
or a test) uses to turn a set of providers plus the day's selected sectors into an
attributed, de-duplicated, scored, sector-matched news snapshot.  It never fabricates
data: a provider that raises is recorded as an explicit failure, and a day on which
every configured provider fails is reported ``is_valid=False`` for human review rather
than silently treated as an empty-news day.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .dedup import NewsDeduplicator
from .matching import NewsSectorMatch, SectorKeywordSet, SectorMatcher
from .models import NewsItem
from .providers import NewsProvider
from .scoring import ImportanceContext, NewsScorer

__all__ = [
    "DEFAULT_LIQUIDITY_CATEGORIES",
    "DEFAULT_MACRO_CATEGORIES",
    "NewsCollectionResult",
    "NewsCollectionService",
]

# Categories that lift an item's importance because they move policy or liquidity
# for the whole market rather than a single sector.  Kept as data so a desk can tune
# them without touching the scoring maths.
DEFAULT_MACRO_CATEGORIES: frozenset[str] = frozenset(
    {
        "macro_data",
        "macro_analysis",
        "central_bank",
        "monetary_policy",
        "regulation",
        "fiscal_policy",
    }
)
DEFAULT_LIQUIDITY_CATEGORIES: frozenset[str] = frozenset(
    {"central_bank", "monetary_policy", "liquidity", "open_market_operation"}
)


@dataclass
class NewsCollectionResult:
    """The attributed, de-duplicated, scored, sector-matched news snapshot."""

    items: list[NewsItem]
    matches: list[NewsSectorMatch]
    provenance: dict[str, Any]
    quality: dict[str, Any]

    @property
    def is_valid(self) -> bool:
        return bool(self.quality.get("is_valid"))

    def items_as_dicts(self) -> list[dict[str, Any]]:
        return [item.model_dump(mode="json") for item in self.items]

    def matches_as_dicts(self) -> list[dict[str, Any]]:
        return [match.to_dict() for match in self.matches]


class NewsCollectionService:
    """Compose the fetch/dedup/score/match stages into one auditable pass."""

    def __init__(
        self,
        *,
        deduplicator: NewsDeduplicator | None = None,
        scorer: NewsScorer | None = None,
        matcher: SectorMatcher | None = None,
        macro_categories: frozenset[str] = DEFAULT_MACRO_CATEGORIES,
        liquidity_categories: frozenset[str] = DEFAULT_LIQUIDITY_CATEGORIES,
        max_items: int | None = None,
    ) -> None:
        self.deduplicator = deduplicator or NewsDeduplicator()
        self.scorer = scorer or NewsScorer()
        self.matcher = matcher or SectorMatcher()
        self.macro_categories = macro_categories
        self.liquidity_categories = liquidity_categories
        self.max_items = max_items

    def collect(
        self,
        providers: Sequence[NewsProvider],
        keyword_sets: Sequence[SectorKeywordSet],
        *,
        window_start: datetime,
        window_end: datetime,
        categories: Sequence[str] | None = None,
        keywords: Sequence[str] | None = None,
    ) -> NewsCollectionResult:
        raw_items, provider_stats, failures = self._fetch_all(
            providers, window_start, window_end, categories, keywords
        )

        dedup = self.deduplicator.deduplicate(raw_items)
        primaries = dedup.items
        confirmations = {
            group.primary.id: 1 + len(group.supporting) for group in dedup.groups
        }

        # Match before scoring: a match's relevance feeds each item's importance, and
        # matching only needs the item's text/codes (not its not-yet-computed scores).
        matches = self.matcher.match(primaries, keyword_sets)
        best_relevance: dict[str, float] = {}
        for match in matches:
            prior = best_relevance.get(match.news_id, 0.0)
            best_relevance[match.news_id] = max(prior, match.relevance_score)

        scored = [
            self.scorer.score(
                item,
                ImportanceContext(
                    is_macro_policy=item.category in self.macro_categories,
                    affects_market_liquidity=item.category in self.liquidity_categories,
                    sector_relevance=best_relevance.get(item.id, 0.0),
                    confirmation_sources=confirmations.get(item.id, 1),
                    now=window_end,
                ),
            )
            for item in primaries
        ]
        scored.sort(
            key=lambda item: (-item.importance_score, -item.credibility_score, item.id)
        )
        if self.max_items is not None:
            scored = scored[: self.max_items]

        retained_ids = {item.id for item in scored}
        retained_matches = [match for match in matches if match.news_id in retained_ids]

        quality = self._quality(
            configured=len(providers),
            fetched=len(raw_items),
            retained=len(scored),
            failures=failures,
        )
        provenance = {
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "providers": provider_stats,
            "failed_providers": failures,
            "fetched_items": len(raw_items),
            "deduplicated_items": len(primaries),
            "duplicate_count": dedup.duplicate_count,
            "ambiguous_pairs": len(dedup.ambiguous_pairs),
            "retained_items": len(scored),
            "sector_matches": len(retained_matches),
            "max_items": self.max_items,
        }
        return NewsCollectionResult(
            items=scored,
            matches=retained_matches,
            provenance=provenance,
            quality=quality,
        )

    def _fetch_all(
        self,
        providers: Sequence[NewsProvider],
        window_start: datetime,
        window_end: datetime,
        categories: Sequence[str] | None,
        keywords: Sequence[str] | None,
    ) -> tuple[list[NewsItem], list[dict[str, Any]], list[dict[str, Any]]]:
        raw_items: list[NewsItem] = []
        provider_stats: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        for provider in providers:
            name = getattr(provider, "provider_name", type(provider).__name__)
            try:
                fetched = provider.fetch(window_start, window_end, categories, keywords)
            except Exception as exc:
                # A real provider failing must never fall back to mock data; it is an
                # explicit, attributable failure the caller and archive can see.
                failures.append({"provider": name, "error_type": type(exc).__name__})
                continue
            raw_items.extend(fetched)
            provider_stats.append({"provider": name, "fetched": len(fetched)})
        return raw_items, provider_stats, failures

    def _quality(
        self,
        *,
        configured: int,
        fetched: int,
        retained: int,
        failures: list[dict[str, Any]],
    ) -> dict[str, Any]:
        issues: list[dict[str, Any]] = []
        if configured == 0:
            is_valid = False
            issues.append(
                {
                    "code": "news_no_sources",
                    "severity": "error",
                    "message": "No news providers were configured for a real review",
                }
            )
        elif len(failures) >= configured and fetched == 0:
            is_valid = False
            issues.append(
                {
                    "code": "news_collection_failed",
                    "severity": "error",
                    "message": "Every configured news provider failed",
                }
            )
        elif failures:
            is_valid = True
            issues.append(
                {
                    "code": "news_source_partial_failure",
                    "severity": "warning",
                    "message": "One or more news providers failed; retained reachable-source items",
                }
            )
        else:
            is_valid = True
        return {
            "dataset": "news",
            "checked_rows": fetched,
            "valid_rows": retained,
            "is_valid": is_valid,
            "issues": issues,
        }
