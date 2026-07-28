"""Tests for the relational news store (NewsRepository over the news_* tables)."""

from __future__ import annotations

from datetime import date
from typing import Any

from market_review.app.db import Database
from market_review.app.repositories import NewsRepository

_DAY = date(2026, 7, 22)


def _db() -> Database:
    database = Database("sqlite:///:memory:")
    database.create_all()
    return database


def _item(news_id: str, url: str, title: str, importance: float = 0.5) -> dict[str, Any]:
    return {
        "id": news_id,
        "url": url,
        "title": title,
        "source": "Test Source",
        "source_type": "rss",
        "published_at": "2026-07-22T09:00:00+00:00",
        "importance_score": importance,
        "credibility_score": 0.9,
        "relevance_score": 0.1,
        "causal_confidence": "none",
        "category": "macro",
        "region": "china",
        "is_mock": False,
    }


def test_record_snapshot_persists_items_ordered_by_importance_and_a_job_row() -> None:
    database = _db()
    with database.session() as session:
        job = NewsRepository(session).record_snapshot(
            _DAY,
            [_item("a", "http://x/1", "T1", 0.7), _item("b", "http://x/2", "T2", 0.3)],
            provenance={"provider": "rss", "status": "completed", "fetched_items": 2},
            quality={"is_valid": True},
        )
        assert job.retained_items == 2
        assert job.is_valid is True

    with database.session() as session:
        repo = NewsRepository(session)
        items = repo.items_for(_DAY)
        assert [item.news_id for item in items] == ["a", "b"]
        assert items[0].url == "http://x/1"
        assert items[0].source_type == "rss"
        jobs = repo.recent_jobs()
        assert len(jobs) == 1
        assert jobs[0].fetched_items == 2


def test_record_snapshot_upserts_repeated_ids_within_a_day() -> None:
    database = _db()
    with database.session() as session:
        repo = NewsRepository(session)
        repo.record_snapshot(_DAY, [_item("a", "http://x/1", "T1", 0.5)])
        repo.record_snapshot(_DAY, [_item("a", "http://x/1", "T1 updated", 0.9)])

    with database.session() as session:
        items = NewsRepository(session).items_for(_DAY)
        assert len(items) == 1
        assert items[0].title == "T1 updated"


def test_record_snapshot_skips_unattributable_items() -> None:
    database = _db()
    with database.session() as session:
        NewsRepository(session).record_snapshot(
            _DAY,
            [{"title": "no id or url"}, _item("a", "http://x/1", "attributable")],
        )

    with database.session() as session:
        items = NewsRepository(session).items_for(_DAY)
        assert [item.news_id for item in items] == ["a"]
