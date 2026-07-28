"""Pipeline market-data request contracts that run without external providers."""

from __future__ import annotations

import json
from datetime import date

import pandas as pd
from market_review.app.config import Settings
from market_review.app.pipeline import (
    DOMESTIC_CHART_INSTRUMENTS,
    OHLCV_INDICATORS,
    OVERNIGHT_OVERSEAS_INSTRUMENTS,
    SAME_DAY_OVERSEAS_INSTRUMENTS,
    DailyReviewPipeline,
    _missing_ohlc_codes,
)
from market_review.app.providers.mock import MockProvider
from market_review.app.repositories import ReviewRepository


class RecordingMockProvider(MockProvider):
    """Mock data provider that records every historical-quote indicator request."""

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)
        self.history_indicator_calls: list[tuple[str, ...]] = []

    def get_history_quotes(
        self,
        codes: list[str],
        start_date: date,
        end_date: date,
        indicators: list[str],
        interval: str = "D",
        adjustment: str = "none",
    ):
        self.history_indicator_calls.append(tuple(indicators))
        return super().get_history_quotes(
            codes, start_date, end_date, indicators, interval, adjustment
        )


class MissingOverseasHistoryMockProvider(RecordingMockProvider):
    """Simulate an authorised feed that returns no S&P 500 history."""

    def get_history_quotes(
        self,
        codes: list[str],
        start_date: date,
        end_date: date,
        indicators: list[str],
        interval: str = "D",
        adjustment: str = "none",
    ):
        result = super().get_history_quotes(
            codes, start_date, end_date, indicators, interval, adjustment
        )
        if set(codes) == set(OVERNIGHT_OVERSEAS_INSTRUMENTS):
            return result.loc[result["code"] != "SPX.GI"].copy()
        return result


def test_pipeline_requests_pre_close_for_all_historical_data(tmp_path, monkeypatch) -> None:
    review_date = date(2024, 12, 31)
    provider = RecordingMockProvider(as_of_date=review_date, history_days=320)
    database_url = f"sqlite:///{(tmp_path / 'market_review.db').as_posix()}"
    pipeline = DailyReviewPipeline(
        settings=Settings(mock_mode=True, auto_publish=False, database_url=database_url),
        market_provider=provider,
        root_dir=tmp_path,
    )
    monkeypatch.setattr(pipeline.documents, "export_all", lambda *_args, **_kwargs: {})

    result = pipeline.run(
        review_date,
        force=True,
        skip_news=True,
        skip_llm=True,
        skip_charts=True,
        mock=True,
    )

    assert result.status == "pending_review"
    assert "pre_close" in OHLCV_INDICATORS
    assert provider.history_indicator_calls
    assert all(call == tuple(OHLCV_INDICATORS) for call in provider.history_indicator_calls)
    with pipeline.database.session() as session:
        record = ReviewRepository(session).get(review_date)
    chart_codes = [item["code"] for item in record.version.charts_snapshot["charts"]]
    assert chart_codes[: len(DOMESTIC_CHART_INSTRUMENTS)] == list(DOMESTIC_CHART_INSTRUMENTS)
    overseas_offset = len(DOMESTIC_CHART_INSTRUMENTS)
    assert chart_codes[
        overseas_offset: overseas_offset + len(OVERNIGHT_OVERSEAS_INSTRUMENTS)
    ] == list(OVERNIGHT_OVERSEAS_INSTRUMENTS)
    hong_kong_offset = overseas_offset + len(OVERNIGHT_OVERSEAS_INSTRUMENTS)
    assert chart_codes[
        hong_kong_offset: hong_kong_offset + len(SAME_DAY_OVERSEAS_INSTRUMENTS)
    ] == list(SAME_DAY_OVERSEAS_INSTRUMENTS)
    assert len(chart_codes) == (
        len(DOMESTIC_CHART_INSTRUMENTS)
        + len(OVERNIGHT_OVERSEAS_INSTRUMENTS)
        + len(SAME_DAY_OVERSEAS_INSTRUMENTS)
        + 10
    )
    facts = record.version.facts_snapshot
    assert facts["overseas_market_as_of"] == "2024-12-30"
    market_codes = {item["code"] for item in facts["market"]}
    assert set(OVERNIGHT_OVERSEAS_INSTRUMENTS).issubset(market_codes)
    assert set(SAME_DAY_OVERSEAS_INSTRUMENTS).issubset(market_codes)


def test_pipeline_auto_publishes_only_after_successful_validation(tmp_path, monkeypatch) -> None:
    review_date = date(2024, 12, 31)
    database_url = f"sqlite:///{(tmp_path / 'market_review.db').as_posix()}"
    pipeline = DailyReviewPipeline(
        settings=Settings(mock_mode=True, auto_publish=True, database_url=database_url),
        root_dir=tmp_path,
    )
    monkeypatch.setattr(pipeline.documents, "export_all", lambda *_args, **_kwargs: {})

    result = pipeline.run(
        review_date,
        force=True,
        skip_news=True,
        skip_llm=True,
        skip_charts=True,
        mock=True,
    )

    assert result.status == "published"
    with pipeline.database.session() as session:
        record = ReviewRepository(session).get_published(review_date)
    assert record.version.status == "published"
    assert record.review.published_version == record.version.version


def test_llm_context_is_compact_and_excludes_audit_only_payloads(tmp_path) -> None:
    pipeline = DailyReviewPipeline(
        settings=Settings(
            mock_mode=True,
            database_url=f"sqlite:///{(tmp_path / 'market_review.db').as_posix()}",
            deepseek_llm_context_max_chars=2000,
        ),
        root_dir=tmp_path,
    )
    long_text = "x" * 800
    facts = {
        "review_date": "2024-12-31",
        "market": [
            {"code": f"INDEX.{index}", "name": f"Index {index}", "close": 100 + index, "pct_change": 0.1, "amount": 100_000_000, "raw": {"provider_blob": long_text}}
            for index in range(12)
        ],
        "ranking": {
            "top_gainers": [{"code": "GAIN", "name": "Gainer", "change_pct": 2.0, "amount": 100_000_000}],
            "top_losers": [{"code": "LOSE", "name": "Loser", "change_pct": -2.0, "amount": 100_000_000}],
            "full_ranking": [{"raw": {"provider_blob": long_text}} for _ in range(200)],
        },
        "selected_sectors": [
            {"code": f"SEC.{index}", "name": f"Sector {index}", "change_pct": 1.0, "amount": 100_000_000, "raw": {"provider_blob": long_text}}
            for index in range(8)
        ],
        "technicals": {
            f"SEC.{index}": {"code": f"SEC.{index}", "name": f"Sector {index}", "close": 100, "trend": "up", "supports": [90], "resistances": [110], "moving_averages": {"ma_5": 99, "ma_10": 98, "ma_20": 97}, "raw": {"provider_blob": long_text}}
            for index in range(8)
        },
        "news": [
            {"title": f"News {index}", "source": "Unit", "published_at": "2024-12-31T10:00:00+00:00", "summary": long_text, "url": f"https://official.example/{index}", "raw": {"provider_blob": long_text}}
            for index in range(8)
        ],
        "data_quality": {"is_valid": True, "issues": [long_text]},
        "chart_assets": {"large": long_text},
    }

    context = pipeline._llm_context(facts)
    rendered = json.dumps(context, ensure_ascii=False, separators=(",", ":"))

    assert len(rendered) <= pipeline.settings.deepseek_llm_context_max_chars
    assert "full_ranking" not in rendered
    assert '"raw"' not in rendered
    assert "chart_assets" not in rendered
    assert len(context["news"]) <= 8


def test_pipeline_skips_empty_overseas_chart_and_records_coverage(tmp_path, monkeypatch) -> None:
    review_date = date(2024, 12, 31)
    provider = MissingOverseasHistoryMockProvider(as_of_date=review_date, history_days=320)
    database_url = f"sqlite:///{(tmp_path / 'market_review.db').as_posix()}"
    pipeline = DailyReviewPipeline(
        settings=Settings(mock_mode=True, auto_publish=False, database_url=database_url),
        market_provider=provider,
        root_dir=tmp_path,
    )
    monkeypatch.setattr(pipeline.documents, "export_all", lambda *_args, **_kwargs: {})

    pipeline.run(
        review_date,
        force=True,
        skip_news=True,
        skip_llm=True,
        skip_charts=True,
        mock=True,
    )

    with pipeline.database.session() as session:
        record = ReviewRepository(session).get(review_date)
    facts = record.version.facts_snapshot
    charts = record.version.charts_snapshot["charts"]
    spx_chart = next(item for item in charts if item["code"] == "SPX.GI")

    assert "SPX.GI" not in facts["technicals"]
    assert facts["data_quality"]["overseas"]["chart_history_missing_codes"] == ["SPX.GI"]
    assert facts["data_quality"]["overseas"]["chart_history_available_codes"] == [
        "DJI.GI",
        "NDX.GI",
        "SOX.GI",
        "HSTECH.HI",
    ]
    assert spx_chart["fallback_reason"] == "history_not_current_as_of_2024-12-30"
    assert spx_chart["data_available"] is False


def test_missing_ohlc_codes_rejects_stale_overseas_bar() -> None:
    rows = pd.DataFrame([
        {
            "code": "SPX.GI",
            "date": "2024-12-27",
            "open": 1.0,
            "high": 2.0,
            "low": 0.5,
            "close": 1.5,
        }
    ])

    assert _missing_ohlc_codes(rows, ["SPX.GI"]) == []
    assert _missing_ohlc_codes(rows, ["SPX.GI"], as_of=date(2024, 12, 30)) == ["SPX.GI"]
