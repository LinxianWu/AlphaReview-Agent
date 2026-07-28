"""Three-layer, attribution-preserving news deduplication.

Layer 1 collapses identical canonical URLs, layer 2 collapses identical normalized
title hashes, and layer 3 groups near-duplicate headlines with cheap local
similarity (SequenceMatcher + bigram Jaccard).  Only pairs that land in an
*ambiguous* similarity band are handed to an optional, injected batch judge (a
single DeepSeek-Flash call per day) — never one model call per pair.  When no judge
is supplied, ambiguous pairs are conservatively kept distinct rather than merged.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from .models import NewsItem, normalize_title

__all__ = [
    "DedupGroup",
    "DedupResult",
    "NewsDeduplicator",
    "canonical_url",
]

_TRACKING_PREFIXES = ("utm_", "spm", "from", "src", "ref", "wechat")
# A pluggable judge decides, for a batch of ambiguous title pairs, which indices are
# the same event.  It returns groups of indices into the *pairs* list it was given.
BatchJudge = Callable[[Sequence[tuple[str, str]]], Sequence[Sequence[int]]]


def canonical_url(url: str) -> str:
    """Return a comparison-stable URL: lowercased host, no fragment/tracking params."""

    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower() or "https"
    netloc = parsed.netloc.lower()
    query_pairs = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=False)
        if not any(key.lower().startswith(prefix) for prefix in _TRACKING_PREFIXES)
    ]
    query = urlencode(sorted(query_pairs))
    path = parsed.path.rstrip("/") or "/"
    return urlunparse((scheme, netloc, path, "", query, ""))


def _bigrams(value: str) -> set[str]:
    normalized = normalize_title(value)
    if len(normalized) < 2:
        return {normalized} if normalized else set()
    return {normalized[index : index + 2] for index in range(len(normalized) - 1)}


def _similarity(left: str, right: str) -> float:
    left_norm, right_norm = normalize_title(left), normalize_title(right)
    if not left_norm or not right_norm:
        return 0.0
    ratio = SequenceMatcher(None, left_norm, right_norm).ratio()
    left_grams, right_grams = _bigrams(left), _bigrams(right)
    union = left_grams | right_grams
    jaccard = len(left_grams & right_grams) / len(union) if union else 0.0
    return max(ratio, jaccard)


def _priority(item: NewsItem) -> tuple[float, float, int, str]:
    """Sort key selecting the primary of a duplicate group.

    Higher credibility wins; ties break to the earliest authoritative publish time,
    then to source-type rank (official/ifind before aggregated feeds), then URL.
    """

    source_rank = {"official": 0, "ifind": 1, "public_api": 2, "rss": 3, "manual": 4}
    return (
        -item.credibility_score,
        item.published_at.timestamp(),
        source_rank.get(item.source_type, 9),
        item.source_url,
    )


@dataclass
class DedupGroup:
    primary: NewsItem
    supporting: list[NewsItem] = field(default_factory=list)
    method: str = "url"

    @property
    def supporting_urls(self) -> list[str]:
        return [item.source_url for item in self.supporting]


@dataclass
class DedupResult:
    groups: list[DedupGroup]
    ambiguous_pairs: list[tuple[str, str]] = field(default_factory=list)

    @property
    def items(self) -> list[NewsItem]:
        return [group.primary for group in self.groups]

    @property
    def duplicate_count(self) -> int:
        return sum(len(group.supporting) for group in self.groups)


class NewsDeduplicator:
    def __init__(
        self,
        *,
        duplicate_threshold: float = 0.86,
        ambiguous_threshold: float = 0.72,
        batch_judge: BatchJudge | None = None,
    ) -> None:
        if not 0.0 < ambiguous_threshold <= duplicate_threshold <= 1.0:
            raise ValueError("thresholds must satisfy 0 < ambiguous <= duplicate <= 1")
        self.duplicate_threshold = duplicate_threshold
        self.ambiguous_threshold = ambiguous_threshold
        self.batch_judge = batch_judge

    def deduplicate(self, items: Iterable[NewsItem]) -> DedupResult:
        # Layer 1 + 2: exact collapse on canonical URL, then on normalized title hash.
        collapsed: dict[str, DedupGroup] = {}
        order: list[str] = []
        for item in items:
            key = canonical_url(item.source_url)
            existing = collapsed.get(key)
            if existing is None:
                collapsed[key] = DedupGroup(primary=item, method="url")
                order.append(key)
            else:
                self._absorb(existing, item, method="url")

        by_title: dict[str, DedupGroup] = {}
        title_order: list[str] = []
        for key in order:
            group = collapsed[key]
            thash = group.primary.title_hash
            existing = by_title.get(thash)
            if existing is None:
                by_title[thash] = group
                title_order.append(thash)
            else:
                self._merge_groups(existing, group, method="title_hash")

        surviving = [by_title[thash] for thash in title_order]

        # Layer 3: near-duplicate grouping on remaining primaries.
        return self._semantic_merge(surviving)

    def _semantic_merge(self, groups: list[DedupGroup]) -> DedupResult:
        merged: list[DedupGroup] = []
        ambiguous: list[tuple[str, str]] = []
        ambiguous_targets: list[tuple[DedupGroup, DedupGroup]] = []
        for group in groups:
            match: DedupGroup | None = None
            for candidate in merged:
                score = _similarity(group.primary.title, candidate.primary.title)
                if score >= self.duplicate_threshold:
                    match = candidate
                    break
                if score >= self.ambiguous_threshold:
                    ambiguous.append((candidate.primary.title, group.primary.title))
                    ambiguous_targets.append((candidate, group))
            if match is not None:
                self._merge_groups(match, group, method="semantic")
            else:
                merged.append(group)

        if self.batch_judge is not None and ambiguous:
            self._apply_batch_judge(ambiguous, ambiguous_targets, merged)

        return DedupResult(groups=merged, ambiguous_pairs=ambiguous)

    def _apply_batch_judge(
        self,
        ambiguous: list[tuple[str, str]],
        targets: list[tuple[DedupGroup, DedupGroup]],
        merged: list[DedupGroup],
    ) -> None:
        judge = self.batch_judge
        if judge is None:
            return
        for indices in judge(ambiguous):
            for index in indices:
                if not 0 <= index < len(targets):
                    continue
                keeper, duplicate = targets[index]
                if duplicate in merged and keeper in merged:
                    self._merge_groups(keeper, duplicate, method="semantic_llm")
                    merged.remove(duplicate)

    def _absorb(self, group: DedupGroup, item: NewsItem, *, method: str) -> None:
        if _priority(item) < _priority(group.primary):
            group.supporting.insert(0, group.primary)
            group.primary = item
            group.method = method
        else:
            group.supporting.append(item)

    def _merge_groups(self, keeper: DedupGroup, other: DedupGroup, *, method: str) -> None:
        candidates = [other.primary, *other.supporting]
        for candidate in candidates:
            self._absorb(keeper, candidate, method=method)
        if keeper.method == "url":
            keeper.method = method
