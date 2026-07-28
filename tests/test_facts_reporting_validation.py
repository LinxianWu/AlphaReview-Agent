"""Tests for content-addressed facts and local report validation boundaries."""

from __future__ import annotations

import json

import pytest
from market_review.app.services.facts import FactSnapshotService
from market_review.app.services.reporting import ReportService
from market_review.app.services.validation import ValidationService


def _build_facts():
    ranking = {
        "full_ranking": [
            {
                "code": "GAIN.A",
                "name": "Gain A",
                "change_pct": 10.0,
                "amount": 100.0,
                "pure_rank": 1,
            },
            {
                "code": "LOSS.A",
                "name": "Loss A",
                "change_pct": -10.0,
                "amount": 50.0,
                "pure_rank": 2,
            },
        ],
        "top_gainers": [
            {
                "code": "GAIN.A",
                "name": "Gain A",
                "change_pct": 10.0,
                "amount": 100.0,
                "pure_rank": 1,
            }
        ],
        "top_losers": [
            {
                "code": "LOSS.A",
                "name": "Loss A",
                "change_pct": -10.0,
                "amount": 50.0,
                "pure_rank": 2,
            }
        ],
    }
    return FactSnapshotService().build(
        review_date="2024-01-02",
        market=[{"code": "000001.SH", "name": "Index", "close": 100.0, "change_pct": 1.25}],
        ranking=ranking,
        technicals={
            "GAIN.A": {
                "code": "GAIN.A",
                "close": 110.0,
                "moving_averages": {"ma_20": 100.0},
                "supports": [105.0],
                "resistances": [115.0],
                "trend": "up",
            }
        },
        news=[
            {
                "title": "Unit-test source item",
                "source": "Unit Source",
                "published_at": "2024-01-02T10:00:00+08:00",
                "url": "https://example.test/news/1",
            }
        ],
        data_quality={"is_valid": True, "issues": []},
        provenance={
            "provider": "mock",
            "token": "unit-direct-secret",
            "headers": {"Authorization": "Bearer unit-nested-secret"},
        },
    )


def test_facts_are_stable_and_do_not_retain_direct_or_nested_credentials() -> None:
    snapshot = _build_facts()
    serialized = snapshot.to_dict()
    rendered = json.dumps(serialized, ensure_ascii=False)

    assert serialized["facts_version"] == snapshot.facts_version
    assert FactSnapshotService().ensure(serialized).facts_version == snapshot.facts_version
    # Provider request metadata must never make a credential recoverable from a snapshot.
    assert "unit-direct-secret" not in rendered
    assert "unit-nested-secret" not in rendered


def test_facts_version_changes_when_business_content_changes_and_tampering_is_rejected() -> None:
    service = FactSnapshotService()
    first = _build_facts()
    second = service.build(review_date="2024-01-03")
    assert first.facts_version != second.facts_version

    tampered = first.to_dict()
    tampered["market"][0]["close"] = 999.0
    with pytest.raises(ValueError, match="version"):
        service.ensure(tampered)


def test_facts_validator_accepts_a_complete_snapshot_and_rejects_future_news() -> None:
    validator = ValidationService()
    good = _build_facts()
    assert validator.validate_facts(good).is_valid is True

    bad = good.to_dict()
    bad["news"][0]["published_at"] = "2024-01-03T10:00:00+08:00"
    # The advertised content hash is now deliberately stale; recompute it through build.
    future = FactSnapshotService().build(
        review_date="2024-01-02",
        market=bad["market"],
        ranking=bad["ranking"],
        selected_sectors=bad["selected_sectors"],
        technicals=bad["technicals"],
        news=bad["news"],
        news_matches=bad["news_matches"],
        data_quality=bad["data_quality"],
        provenance=bad["provenance"],
    )
    report = validator.validate_facts(future)
    assert report.is_valid is False
    assert any(issue.code == "future_news" for issue in report.errors)


def test_deterministic_report_reuses_facts_version_and_passes_local_validation() -> None:
    facts = _build_facts()
    service = ReportService()
    first = service.build(facts)
    second = service.build(facts)

    assert first.facts_version == facts.facts_version
    assert first.report_version == second.report_version
    assert first.markdown
    assert "data-facts-version" in first.html
    assert ValidationService().validate_report(first, facts).is_valid is True


def test_report_starts_with_core_viewpoint_section() -> None:
    facts = _build_facts()
    report = ReportService().build(facts)

    assert report.sections[0].title == "核心观点"
    assert report.markdown.index("## 核心观点") < report.markdown.index("## 一、市场全景与交易特征")
    assert "<h2>核心观点</h2>" in report.html
    assert "投资经理结论｜" in report.sections[0].markdown
    assert "配置取舍｜" in report.sections[0].markdown
    assert "风险边界｜" in report.sections[0].markdown


def test_report_can_render_a_validated_investment_manager_brief_with_sources() -> None:
    facts = _build_facts()
    report = ReportService().build(
        facts,
        investment_manager_brief={
            "paragraph": "First paragraph verifies that a summary can preserve a natural paragraph boundary.\n\nSecond paragraph confirms that export rendering must not flatten the review.",
            "source_urls": ["https://example.test/news/1"],
        },
    )

    assert report.deterministic is False
    assert "First paragraph verifies" in report.markdown
    assert "https://example.test/news/1" not in report.markdown
    assert 'href="https://example.test/news/1"' in report.html
    assert "boundary.\n\nSecond" in report.markdown
    assert report.html.count("<p>") >= 3
    assert ValidationService().validate_report(report, facts).is_valid is True


def test_report_validator_flags_ungrounded_decimal_secret_and_unapproved_url() -> None:
    facts = _build_facts()
    report = {
        "facts_version": facts.facts_version,
        "markdown": "Observation 999.99. api_key=unit-report-secret https://untrusted.example/report",
    }

    validation = ValidationService().validate_report(report, facts)
    codes = {issue.code for issue in validation.issues}
    assert {"number_not_in_facts", "sensitive_content", "unapproved_source_url"} <= codes


def test_report_validator_accepts_absolute_display_of_a_negative_fact() -> None:
    facts = FactSnapshotService().build(
        review_date="2024-01-02",
        market=[],
        ranking={"full_ranking": [{"change_pct": -4.26779}], "top_gainers": [], "top_losers": []},
        data_quality={"is_valid": True, "issues": []},
    )
    report = {
        "facts_version": facts.facts_version,
        "markdown": "该方向当日跌4.27%，需继续观察。",
    }

    assert ValidationService().validate_report(report, facts).is_valid is True


def test_report_validator_accepts_decimal_literals_from_attributed_news() -> None:
    facts = FactSnapshotService().build(
        review_date="2024-01-02",
        ranking={"full_ranking": [], "top_gainers": [], "top_losers": []},
        news=[
            {
                "title": "工业利润增长18.7%",
                "source": "官方来源",
                "published_at": "2024-01-02T10:00:00+08:00",
                "summary": "龙头公司单日成交1411.87亿元。",
                "url": "https://example.test/news/decimal",
            }
        ],
        data_quality={"is_valid": True, "issues": []},
    )
    report = {
        "facts_version": facts.facts_version,
        "markdown": (
            "## 新闻\n\n"
            "- 工业利润增长18.7%｜官方来源｜2024-01-02\n"
            "- 龙头公司单日成交1411.87亿元。\n"
            "<!-- source-url: https://example.test/news/decimal -->"
        ),
    }

    validation = ValidationService().validate_report(report, facts)

    assert validation.is_valid is True
    assert not any(issue.code == "number_not_in_facts" for issue in validation.issues)


def test_report_validator_requires_the_supplied_facts_version() -> None:
    facts = _build_facts()
    report = {"facts_version": "wrong-version", "markdown": "No decimal literals here."}

    validation = ValidationService().validate_report(report, facts)
    assert any(issue.code == "report_facts_version_mismatch" for issue in validation.errors)


def test_report_includes_a_fact_bound_overseas_market_section() -> None:
    facts = FactSnapshotService().build(
        review_date="2024-01-02",
        market=[
            {"code": "000001.SH", "close": 100.0, "pct_change": 1.25},
            {"code": "NDX.GI", "close": 17000.0, "pct_change": 0.50},
            {"code": "SOX.GI", "close": 4500.0, "pct_change": -0.75},
        ],
        ranking={"full_ranking": [], "top_gainers": [], "top_losers": []},
        data_quality={"is_valid": True, "issues": []},
    )
    report = ReportService().build(facts)

    overseas = next(section for section in report.sections if "海外市场" in section.title)
    assert "NDX.GI" in overseas.markdown
    assert "SOX.GI" in overseas.markdown
    assert "纳斯达克100" in overseas.markdown
    assert "费城半导体指数" in overseas.markdown
    assert ValidationService().validate_report(report, facts).is_valid is True
