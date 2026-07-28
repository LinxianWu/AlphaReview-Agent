"""Deterministic analytics tests: validation, universe ranking, and OHLCV indicators."""

from __future__ import annotations

from copy import deepcopy
from datetime import date

import pytest
from market_review.app.services.data_quality import DataQualityService
from market_review.app.services.ranking import RankingService
from market_review.app.services.technical import TechnicalAnalysisService


def test_ohlcv_quality_rejects_invalid_ranges_duplicates_and_stale_data(
    sample_ohlcv: list[dict[str, object]],
) -> None:
    rows = deepcopy(sample_ohlcv[:2])
    rows.append(
        {
            "date": "2024-01-02",  # same instrument/date as the preceding record
            "code": "UNIT.TEST",
            "open": 10,
            "high": 9,
            "low": 11,
            "close": 12,
            "volume": -1,
            "amount": "not-a-number",
        }
    )

    report = DataQualityService().assess_ohlcv(rows, as_of="2024-01-05", max_staleness_days=0)

    assert report.is_valid is False
    assert report.valid_rows == 2
    codes = {issue.code for issue in report.errors}
    assert {
        "duplicate_bar",
        "invalid_ohlc_range",
        "invalid_high_low",
        "invalid_nonnegative_field",
        "stale_data",
    } <= codes


def test_cross_section_quality_requires_supported_category_pre_close_and_review_date() -> None:
    rows = [
        {
            "code": "IND.OK",
            "category": "industry",
            "date": "2024-01-02",
            "close": 101,
            "pre_close": 100,
        },
        {
            "code": "FUND.BAD",
            "category": "fund",
            "date": "2024-01-02",
            "close": 101,
            "pre_close": 100,
        },
        {
            "code": "STALE.BAD",
            "category": "concept",
            "date": "2024-01-01",
            "close": 101,
            "pre_close": 100,
        },
        {
            "code": "NO.PRE",
            "category": "concept",
            "date": "2024-01-02",
            "close": 101,
            "pre_close": None,
        },
    ]

    report = DataQualityService().assess_cross_section(rows, as_of=date(2024, 1, 2))

    assert report.checked_rows == 4
    assert report.valid_rows == 1
    codes = {issue.code for issue in report.errors}
    assert {"unsupported_category", "stale_cross_section_row", "missing_pre_close"} <= codes


def test_ranking_filters_universe_and_keeps_full_rank_for_losers() -> None:
    review_date = "2024-01-02"
    rows = [
        {
            "code": "GAIN.A",
            "name": "Gain A",
            "category": "industry",
            "date": review_date,
            "close": 110,
            "pre_close": 100,
            "amount": 90,
        },
        {
            "code": "TIE.LOW",
            "name": "Tie low",
            "category": "industry",
            "date": review_date,
            "close": 110,
            "pre_close": 100,
            "amount": 10,
        },
        {
            "code": "TIE.HIGH",
            "name": "Tie high",
            "category": "concept",
            "date": review_date,
            "close": 110,
            "pre_close": 100,
            "amount": 50,
        },
        {
            "code": "GAIN.B",
            "name": "Gain B",
            "category": "concept",
            "date": review_date,
            "close": 105,
            "pre_close": 100,
            "amount": 100,
        },
        {
            "code": "LOSS.A",
            "name": "Loss A",
            "category": "industry",
            "date": review_date,
            "close": 90,
            "pre_close": 100,
            "amount": 20,
        },
        {
            "code": "LOSS.B",
            "name": "Loss B",
            "category": "concept",
            "date": review_date,
            "close": 95,
            "pre_close": 100,
            "amount": 20,
        },
        {
            "code": "BROAD",
            "name": "Broad",
            "category": "industry",
            "date": review_date,
            "close": 108,
            "pre_close": 100,
            "is_broad_market": True,
        },
        {
            "code": "FUND",
            "name": "Fund",
            "category": "fund",
            "date": review_date,
            "close": 108,
            "pre_close": 100,
        },
        {
            "code": "STALE",
            "name": "Stale",
            "category": "industry",
            "date": "2024-01-01",
            "close": 108,
            "pre_close": 100,
        },
        {
            "code": "MISSING",
            "name": "Missing",
            "category": "industry",
            "date": review_date,
            "close": 108,
            "pre_close": None,
        },
    ]

    result = RankingService().rank(rows, review_date=review_date, top_n=2)

    assert [item.code for item in result.full_ranking] == [
        "GAIN.A",
        "TIE.HIGH",
        "TIE.LOW",
        "GAIN.B",
        "LOSS.B",
        "LOSS.A",
    ]
    assert [item.pure_rank for item in result.full_ranking] == [1, 2, 3, 4, 5, 6]
    assert [item.code for item in result.top_gainers] == ["GAIN.A", "TIE.HIGH"]
    assert [(item.code, item.pure_rank) for item in result.top_losers] == [
        ("LOSS.A", 6),
        ("LOSS.B", 5),
    ]
    assert result.excluded_count == 4


def test_ranking_deduplicates_a_sector_without_creating_an_extra_slot() -> None:
    rows = [
        {
            "code": "DUP",
            "name": "older",
            "category": "industry",
            "date": "2024-01-02",
            "close": 102,
            "pre_close": 100,
            "amount": 10,
        },
        {
            "code": "DUP",
            "name": "retained",
            "category": "industry",
            "date": "2024-01-02",
            "close": 103,
            "pre_close": 100,
            "amount": 20,
        },
        {
            "code": "OTHER",
            "name": "other",
            "category": "concept",
            "date": "2024-01-02",
            "close": 101,
            "pre_close": 100,
            "amount": 1,
        },
    ]

    result = RankingService().rank(rows, review_date="2024-01-02", top_n=1)

    assert len(result.full_ranking) == 2
    assert result.full_ranking[0].name == "retained"
    assert result.excluded_count == 1
    assert any("Deduplicated" in warning for warning in result.warnings)


def test_ranking_rejects_invalid_top_n() -> None:
    with pytest.raises(ValueError, match="top_n"):
        RankingService().rank([], top_n=0)


def test_technical_indicators_use_only_bars_at_or_before_as_of(
    sample_ohlcv: list[dict[str, object]],
) -> None:
    service = TechnicalAnalysisService()
    as_of = "2024-01-05"
    expected = service.analyze(
        sample_ohlcv, as_of=as_of, windows=(5,), atr_window=5, level_lookback=5
    )

    future_contamination = deepcopy(sample_ohlcv)
    future_contamination.append(
        {
            "date": "2024-01-06",
            "code": "UNIT.TEST",
            "open": 9000,
            "high": 10000,
            "low": 8000,
            "close": 9999,
            "pre_close": 15,
        }
    )
    actual = service.analyze(
        future_contamination, as_of=as_of, windows=(5,), atr_window=5, level_lookback=5
    )

    assert actual.to_dict() == expected.to_dict()
    assert actual.observations == 5
    assert actual.as_of == date(2024, 1, 5)
    assert actual.close == 14.0
    assert actual.moving_averages == {"ma_5": 12.0}
    assert actual.atr_14 == 2.0
    assert actual.pivot == 13.0
    assert actual.annualized_volatility_pct is not None
    assert all(level <= actual.close for level in actual.supports)
    assert all(level >= actual.close for level in actual.resistances)


def test_technical_analysis_returns_an_explicit_insufficient_data_result() -> None:
    result = TechnicalAnalysisService().analyze([], as_of="2024-01-02")

    assert result.trend == "insufficient_data"
    assert result.close is None
    assert result.observations == 0
    assert "No valid bars" in result.warnings[0]
