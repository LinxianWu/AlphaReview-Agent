"""Real-mode RSS integration tests with no live market or news requests."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

from market_review.app.config import Settings
from market_review.app.exceptions import NewsProviderError
from market_review.app.pipeline import DailyReviewPipeline
from market_review.app.providers.mock import MockProvider
from market_review.app.providers.news_rss import RssNewsItem


class RealModeMarketFixture(MockProvider):
    """Local market fixture that makes the pipeline take its real-news branch."""

    is_mock = False


class RecordingNewsProvider:
    source_count = 2
    last_failures: tuple[dict[str, str], ...] = ()

    def __init__(self, items: list[RssNewsItem]) -> None:
        self.items = items
        self.calls: list[tuple[datetime, datetime]] = []

    def fetch(self, start_at: datetime, end_at: datetime) -> list[RssNewsItem]:
        self.calls.append((start_at, end_at))
        return self.items


class FailingNewsProvider:
    source_count = 2
    last_failures = (
        {"source": "Unavailable Feed", "error_type": "NewsProviderError"},
        {"source": "Another Feed", "error_type": "NewsProviderError"},
    )

    def fetch(self, _start_at: datetime, _end_at: datetime) -> list[RssNewsItem]:
        raise NewsProviderError("all configured RSS/Atom sources failed")


def _pipeline(
    tmp_path: Any, news_provider: Any, review_date: date, *, news_max_items: int = 60
) -> DailyReviewPipeline:
    database_url = f"sqlite:///{(tmp_path / 'market_review.db').as_posix()}"
    return DailyReviewPipeline(
        settings=Settings(
            mock_mode=False,
            auto_publish=False,
            database_url=database_url,
            news_max_items=news_max_items,
            news_lookback_days=1,
        ),
        market_provider=RealModeMarketFixture(as_of_date=review_date, history_days=320),
        news_provider=news_provider,
        root_dir=tmp_path,
    )


def test_real_pipeline_normalizes_matches_and_limits_rss_metadata(
    tmp_path: Any, monkeypatch: Any
) -> None:
    review_date = date(2024, 12, 31)
    provider = RecordingNewsProvider(
        [
            RssNewsItem(
                title="Earlier attributed headline",
                source="Unit Wire",
                published_at=datetime(2024, 12, 31, 8, tzinfo=UTC),
                original_url="https://news.example.test/earlier",
                summary="Feed-only short summary",
                feed_url="https://feeds.example.test/rss",
            ),
            RssNewsItem(
                title="Latest attributed headline",
                source="Unit Wire",
                published_at=datetime(2024, 12, 31, 10, tzinfo=UTC),
                original_url="https://news.example.test/latest",
                summary="Feed-only short summary",
                feed_url="https://feeds.example.test/rss",
            ),
        ]
    )
    pipeline = _pipeline(tmp_path, provider, review_date, news_max_items=1)
    monkeypatch.setattr(pipeline.documents, "export_all", lambda *_args, **_kwargs: {})

    result = pipeline.run(
        review_date,
        force=True,
        skip_llm=True,
        skip_charts=True,
        mock=False,
    )
    facts = pipeline.load_saved_review(review_date)["facts"]

    assert result.is_mock is False
    assert result.status == "pending_review"
    assert len(provider.calls) == 1
    assert provider.calls[0][0].date() == review_date - timedelta(days=1)
    assert provider.calls[0][1].date() == review_date
    # Two distinct headlines survive dedup; the more recent one wins the single retained
    # slot (news_max_items=1) on the importance ranking.
    assert [item["title"] for item in facts["news"]] == ["Latest attributed headline"]
    assert facts["news"][0]["url"] == "https://news.example.test/latest"
    # Metadata-only: the facts item never carries an article body or raw feed payload.
    assert "article_body" not in facts["news"][0]
    assert "raw" not in facts["news"][0]
    # The subsystem also attaches richer attribution the legacy path lacked.
    assert facts["news"][0]["source_type"] == "rss"
    assert 0.0 <= facts["news"][0]["credibility_score"] <= 1.0
    news_provenance = facts["provenance"]["news"]
    assert news_provenance["status"] == "completed"
    assert news_provenance["fetched_items"] == 2
    assert news_provenance["deduplicated_items"] == 2
    assert news_provenance["retained_items"] == 1


def test_real_pipeline_marks_all_news_source_failures_in_quality_and_provenance(
    tmp_path: Any, monkeypatch: Any
) -> None:
    review_date = date(2024, 12, 31)
    pipeline = _pipeline(tmp_path, FailingNewsProvider(), review_date)
    monkeypatch.setattr(pipeline.documents, "export_all", lambda *_args, **_kwargs: {})

    result = pipeline.run(
        review_date,
        force=True,
        skip_llm=True,
        skip_charts=True,
        mock=False,
    )
    facts = pipeline.load_saved_review(review_date)["facts"]

    assert result.status == "validation_failed"
    assert facts["news"] == []
    assert facts["data_quality"]["news"]["is_valid"] is False
    assert facts["data_quality"]["news"]["issues"][0]["code"] == "news_collection_failed"
    assert facts["provenance"]["news"]["status"] == "failed"
    assert len(facts["provenance"]["news"]["failed_sources"]) == 2


def test_skip_news_keeps_real_pipeline_offline(tmp_path: Any, monkeypatch: Any) -> None:
    review_date = date(2024, 12, 31)
    pipeline = _pipeline(tmp_path, FailingNewsProvider(), review_date)
    monkeypatch.setattr(pipeline.documents, "export_all", lambda *_args, **_kwargs: {})

    result = pipeline.run(
        review_date,
        force=True,
        skip_news=True,
        skip_llm=True,
        skip_charts=True,
        mock=False,
    )
    facts = pipeline.load_saved_review(review_date)["facts"]

    assert result.status == "pending_review"
    assert facts["news"] == []
    assert facts["provenance"]["news"]["status"] == "skipped"
