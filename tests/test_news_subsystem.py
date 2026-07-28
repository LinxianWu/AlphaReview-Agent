"""Offline tests for the additive news subsystem (models, dedup, scoring, matching)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from market_review.app.news import (
    ImportanceContext,
    NewsDeduplicator,
    NewsItem,
    NewsScorer,
    SectorMatcher,
    build_keyword_set,
    canonical_url,
    normalize_title,
    title_hash,
)
from pydantic import ValidationError

_PUBLISHED = datetime(2026, 7, 22, 9, 0, tzinfo=UTC)
_RETRIEVED = datetime(2026, 7, 22, 18, 0, tzinfo=UTC)


def _item(
    item_id: str,
    title: str,
    url: str,
    **overrides: Any,
) -> NewsItem:
    payload: dict[str, Any] = {
        "id": item_id,
        "provider": "provider",
        "source": "source",
        "source_type": "rss",
        "title": title,
        "source_url": url,
        "published_at": _PUBLISHED,
        "retrieved_at": _RETRIEVED,
        "credibility_score": 0.9,
    }
    payload.update(overrides)
    return NewsItem(**payload)


# --- models ---------------------------------------------------------------------


def test_title_hash_ignores_source_suffix_and_case() -> None:
    assert title_hash("降准落地 — 中国人民银行") == title_hash("降准落地｜央行")
    assert title_hash("Fed Holds Rates") == title_hash("FED HOLDS RATES")
    assert normalize_title("  A股   午后   回暖  ") == "a股午后回暖"


def test_newsitem_backfills_hashes_and_requires_timezone() -> None:
    item = _item("n1", "央行开展逆回购", "https://pbc.gov.cn/a", summary="规模1000亿元")
    assert item.title_hash == title_hash("央行开展逆回购")
    assert item.content_hash is not None

    with pytest.raises(ValidationError):
        _item("n2", "t", "https://x/a", published_at=datetime(2026, 7, 22, 9, 0))


def test_credibility_and_relevance_are_bounded() -> None:
    with pytest.raises(ValidationError):
        _item("n3", "t", "https://x/a", credibility_score=1.5)


# --- dedup ----------------------------------------------------------------------


def test_canonical_url_strips_tracking_fragment_and_trailing_slash() -> None:
    assert canonical_url("https://X.com/a/?utm_source=x&id=5#frag") == "https://x.com/a?id=5"
    assert canonical_url("https://x.com/a?id=5") == canonical_url("https://x.com/a/?id=5&utm_x=1")


def test_url_layer_collapses_same_canonical() -> None:
    result = NewsDeduplicator().deduplicate(
        [
            _item("a", "标题一", "https://x.com/a?utm_source=w"),
            _item("b", "标题二", "https://x.com/a"),
        ]
    )
    assert len(result.groups) == 1
    assert result.duplicate_count == 1


def test_title_layer_collapses_same_title_different_url() -> None:
    result = NewsDeduplicator().deduplicate(
        [
            _item("a", "国常会部署稳增长 — 新华社", "https://x.com/a"),
            _item("b", "国常会部署稳增长｜央视", "https://y.com/b"),
        ]
    )
    assert len(result.groups) == 1


def test_semantic_layer_merges_near_duplicate() -> None:
    result = NewsDeduplicator().deduplicate(
        [
            _item("a", "A股午后回暖!", "https://x.com/a"),
            _item("b", "A股午后回暖", "https://y.com/b"),
        ]
    )
    assert len(result.groups) == 1
    assert result.groups[0].method in {"semantic", "title_hash"}


def test_ambiguous_pairs_need_a_judge_to_merge() -> None:
    items = [
        _item("a", "光伏大涨", "https://x.com/a"),
        _item("b", "光伏走强", "https://y.com/b"),
    ]
    # A huge ambiguous band with a near-1 duplicate threshold forces the pair to be
    # ambiguous rather than auto-merged, independent of the exact similarity value.
    without_judge = NewsDeduplicator(
        duplicate_threshold=0.999, ambiguous_threshold=0.01
    ).deduplicate(items)
    assert len(without_judge.groups) == 2
    assert without_judge.ambiguous_pairs

    with_judge = NewsDeduplicator(
        duplicate_threshold=0.999,
        ambiguous_threshold=0.01,
        batch_judge=lambda pairs: [[0]],
    ).deduplicate(items)
    assert len(with_judge.groups) == 1


def test_primary_prefers_higher_credibility_then_earliest() -> None:
    result = NewsDeduplicator().deduplicate(
        [
            _item(
                "low",
                "同一事件",
                "https://x.com/a",
                credibility_score=0.7,
                source_type="rss",
            ),
            _item(
                "high",
                "同一事件",
                "https://y.com/b",
                credibility_score=1.0,
                source_type="official",
            ),
        ]
    )
    assert len(result.groups) == 1
    assert result.groups[0].primary.id == "high"
    assert "https://x.com/a" in result.groups[0].supporting_urls


# --- scoring --------------------------------------------------------------------


def test_credibility_lookup_and_formal_review_floor() -> None:
    scorer = NewsScorer()
    assert scorer.credibility_for("official_government") == 1.0
    assert scorer.credibility_for("unknown_tier") == 0.0
    assert scorer.passes_formal_review(_item("a", "t", "https://x/a", credibility_score=0.9))
    assert not scorer.passes_formal_review(
        _item("b", "t", "https://x/b", credibility_score=0.5)
    )


def test_importance_rises_with_macro_liquidity_and_recency() -> None:
    scorer = NewsScorer()
    item = _item("a", "政策", "https://x/a", credibility_score=1.0)
    plain = scorer.importance(item, ImportanceContext(now=_RETRIEVED))
    macro = scorer.importance(
        item,
        ImportanceContext(
            is_macro_policy=True, affects_market_liquidity=True, now=_RETRIEVED
        ),
    )
    assert macro > plain

    recent = scorer.importance(item, ImportanceContext(now=_PUBLISHED + timedelta(hours=1)))
    stale = scorer.importance(item, ImportanceContext(now=_PUBLISHED + timedelta(hours=100)))
    assert recent > stale


# --- matching -------------------------------------------------------------------


def test_build_keyword_set_dedupes_and_filters_short_terms() -> None:
    keyword_set = build_keyword_set(
        code="700780.TI",
        name="半导体",
        aliases=["芯片", "x"],
        chain_terms=["HBM", "DRAM"],
        constituent_codes=["000001.SZ"],
        constituent_names=["模拟一"],
    )
    assert "x" not in keyword_set.keywords  # single char dropped
    assert {"半导体", "芯片", "HBM", "DRAM"} <= keyword_set.keywords
    assert keyword_set.constituent_codes == frozenset({"000001.SZ"})


def test_exact_code_match_marks_constituent_and_low_causal() -> None:
    keyword_set = build_keyword_set(
        code="700780.TI", name="银行", constituent_codes=["000001.SZ"]
    )
    matcher = SectorMatcher()
    matches = matcher.match(
        [_item("n1", "某公司公告", "https://x/a", related_codes=["000001.SZ"])],
        [keyword_set],
    )
    assert len(matches) == 1
    assert "constituent_match" in matches[0].match_method
    assert matches[0].causal_confidence == "low"


def test_keyword_only_match_is_not_causal() -> None:
    keyword_set = build_keyword_set(code="700780.TI", name="半导体", chain_terms=["存储芯片"])
    matcher = SectorMatcher()
    matches = matcher.match(
        [_item("n1", "存储芯片需求回升带动板块", "https://x/a")], [keyword_set]
    )
    assert len(matches) == 1
    assert matches[0].match_method == ["keyword_match"]
    assert matches[0].causal_confidence == "none"


def test_unrelated_news_produces_no_match() -> None:
    keyword_set = build_keyword_set(code="700780.TI", name="半导体", chain_terms=["存储芯片"])
    matcher = SectorMatcher()
    assert matcher.match([_item("n1", "农产品价格走势", "https://x/a")], [keyword_set]) == []


def test_batch_validator_escalates_subthreshold_matches() -> None:
    keyword_set = build_keyword_set(code="700780.TI", name="半导体", chain_terms=["芯片"])
    matcher = SectorMatcher(minimum_relevance=0.9)  # force every local match to be ambiguous
    items = [_item("n1", "芯片行业动态", "https://x/a")]

    assert matcher.match(items, [keyword_set]) == []
    escalated = matcher.match(items, [keyword_set], batch_validator=lambda pairs: [0])
    assert len(escalated) == 1
    assert "llm_batch_validation" in escalated[0].match_method
