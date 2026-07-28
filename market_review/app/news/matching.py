"""Dynamic sector <-> news matching with layered, auditable evidence.

A sector's keyword set is built from more than its bare name — aliases, parent
industry, constituent codes and names, product/industry-chain terms — so a fuzzy
word like "存储" never matches alone.  Matching runs local layers first (exact
code/name, then keyword, then TF-IDF-style relevance) and only escalates the
remaining ambiguous items to an optional single batch LLM call.  Causal confidence
is set conservatively; matching never asserts that news *caused* a move.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field

from .models import CausalConfidence, NewsItem

__all__ = [
    "NewsSectorMatch",
    "SectorKeywordSet",
    "SectorMatcher",
    "build_keyword_set",
]

# Optional batch validator: given (news_title+summary, sector_name) pairs, return the
# indices it judges genuinely related.  One call per day, never per pair.
BatchValidator = Callable[[Sequence[tuple[str, str]]], Sequence[int]]


@dataclass(frozen=True)
class SectorKeywordSet:
    code: str
    name: str
    keywords: frozenset[str]
    constituent_codes: frozenset[str] = frozenset()
    constituent_names: frozenset[str] = frozenset()


@dataclass
class NewsSectorMatch:
    news_id: str
    sector_code: str
    sector_name: str
    matched_keywords: list[str]
    relevance_score: float
    causal_confidence: CausalConfidence
    match_method: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "news_id": self.news_id,
            "sector_code": self.sector_code,
            "sector_name": self.sector_name,
            "matched_keywords": list(self.matched_keywords),
            "relevance_score": self.relevance_score,
            "causal_confidence": self.causal_confidence,
            "match_method": list(self.match_method),
        }


def build_keyword_set(
    *,
    code: str,
    name: str,
    aliases: Iterable[str] = (),
    parent_names: Iterable[str] = (),
    chain_terms: Iterable[str] = (),
    products: Iterable[str] = (),
    policy_terms: Iterable[str] = (),
    constituent_codes: Iterable[str] = (),
    constituent_names: Iterable[str] = (),
) -> SectorKeywordSet:
    """Assemble a de-duplicated keyword set from every available signal source."""

    keywords = {
        term.strip()
        for group in (aliases, parent_names, chain_terms, products, policy_terms, (name,))
        for term in group
        if len(term.strip()) >= 2
    }
    return SectorKeywordSet(
        code=code,
        name=name,
        keywords=frozenset(keywords),
        constituent_codes=frozenset(c.strip() for c in constituent_codes if c.strip()),
        constituent_names=frozenset(n.strip() for n in constituent_names if len(n.strip()) >= 2),
    )


class SectorMatcher:
    def __init__(self, *, minimum_relevance: float = 0.15) -> None:
        self.minimum_relevance = minimum_relevance

    def _haystack(self, item: NewsItem) -> str:
        return f"{item.title}\n{item.summary or ''}".casefold()

    def match(
        self,
        items: Iterable[NewsItem],
        keyword_sets: Sequence[SectorKeywordSet],
        *,
        batch_validator: BatchValidator | None = None,
    ) -> list[NewsSectorMatch]:
        prepared = list(items)
        matches: list[NewsSectorMatch] = []
        ambiguous: list[tuple[str, str]] = []
        ambiguous_index: list[NewsSectorMatch] = []
        for item in prepared:
            haystack = self._haystack(item)
            for keyword_set in keyword_sets:
                match = self._match_one(item, haystack, keyword_set)
                if match is None:
                    continue
                if match.relevance_score >= self.minimum_relevance:
                    matches.append(match)
                elif batch_validator is not None:
                    ambiguous.append((f"{item.title} {item.summary or ''}", keyword_set.name))
                    ambiguous_index.append(match)

        if batch_validator is not None and ambiguous:
            for index in batch_validator(ambiguous):
                if 0 <= index < len(ambiguous_index):
                    match = ambiguous_index[index]
                    match.match_method.append("llm_batch_validation")
                    matches.append(match)
        return sorted(
            matches,
            key=lambda match: (-match.relevance_score, match.sector_code, match.news_id),
        )

    def _match_one(
        self, item: NewsItem, haystack: str, keyword_set: SectorKeywordSet
    ) -> NewsSectorMatch | None:
        methods: list[str] = []
        matched: list[str] = []

        code_hits = set(keyword_set.constituent_codes.intersection(item.related_codes))
        code_hits |= {code for code in keyword_set.constituent_codes if code.casefold() in haystack}
        name_hits = {name for name in keyword_set.constituent_names if name.casefold() in haystack}
        keyword_hits = {term for term in keyword_set.keywords if term.casefold() in haystack}

        if code_hits or name_hits:
            methods.append("constituent_match")
            matched.extend(sorted(code_hits | name_hits))
        if keyword_hits:
            methods.append("keyword_match")
            matched.extend(sorted(keyword_hits))
        if not methods:
            return None

        relevance = self._relevance(len(code_hits), len(name_hits), len(keyword_hits), keyword_set)
        # Exact constituent/name evidence justifies a low causal prior; keyword-only
        # evidence stays at "none" until timing/confirmation is assessed downstream.
        causal: CausalConfidence = "low" if (code_hits or name_hits) else "none"
        return NewsSectorMatch(
            news_id=item.id,
            sector_code=keyword_set.code,
            sector_name=keyword_set.name,
            matched_keywords=list(dict.fromkeys(matched)),
            relevance_score=round(relevance, 6),
            causal_confidence=causal,
            match_method=methods,
        )

    def _relevance(
        self, code_hits: int, name_hits: int, keyword_hits: int, keyword_set: SectorKeywordSet
    ) -> float:
        # Exact code/name evidence is weighted far above generic keyword overlap; the
        # log dampening keeps a headline stuffed with terms from dominating.
        exact = code_hits * 1.0 + name_hits * 0.7
        keyword_pool = max(len(keyword_set.keywords), 1)
        keyword_component = 0.5 * (math.log1p(keyword_hits) / math.log1p(keyword_pool))
        raw = exact + keyword_component
        return raw / (raw + 1.0)
