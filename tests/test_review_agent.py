"""Tests for the auditable review Agent."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from market_review.app.config import Settings
from market_review.app.pipeline import PipelineResult
from market_review.app.services.review_agent import ReviewAgent


def _pipeline_result(output_dir: Path, *, brief: str, report_text: str) -> PipelineResult:
    output_dir.mkdir(parents=True, exist_ok=True)
    generated: dict[str, Any] = {
        "is_mock": False,
        "model": "deepseek-unit",
        "parsed_json": {
            "investment_manager_brief": {
                "paragraph": brief,
                "source_urls": [],
            }
        },
    }
    payloads: dict[str, str] = {
        "facts.json": "{}\n",
        "report.json": "{}\n",
        "report.md": report_text,
        "generated.json": json.dumps(generated, ensure_ascii=False),
        "validation.json": '{"is_valid": true}\n',
        "assets.json": "{}\n",
    }
    for name, content in payloads.items():
        (output_dir / name).write_text(content, encoding="utf-8")
    assets = {
        "html": {"success": True},
        "docx": {"success": True},
        "pdf": {"success": True},
    }
    quality = {
        "is_valid": True,
        "overseas": {
            "chart_history_available_codes": ["SPX.GI"],
            "chart_history_missing_codes": ["HSTECH.HI"],
        },
    }
    return PipelineResult(
        job_id="job",
        review_date=date(2024, 1, 2),
        status="completed",
        is_mock=False,
        facts_version="facts",
        report_version="report",
        output_dir=output_dir,
        assets=assets,
        data_quality=quality,
        validation={"is_valid": True},
    )


def test_agent_artifact_audit_accepts_real_long_segmented_deepseek_output(tmp_path: Path) -> None:
    brief = "\u5e02" * 310 + "\n\n" + "\u573a" * 310
    result = _pipeline_result(
        tmp_path / "report", brief=brief, report_text="## \u6d77\u5916\u5e02\u573a\n\nOK"
    )

    checks = ReviewAgent._artifact_checks(
        result,
        real=True,
        skip_llm=False,
        skip_charts=False,
        strict_overseas=False,
    )
    statuses = {item.name: item.status for item in checks}

    assert statuses["deepseek_real_call"] == "pass"
    assert statuses["deepseek_length"] == "pass"
    assert statuses["deepseek_paragraphs"] == "pass"
    assert statuses["overseas_section"] == "pass"
    assert statuses["text_encoding"] == "pass"
    assert statuses["overseas_charts"] == "pass"


def test_agent_artifact_audit_rejects_short_llm_and_mojibake(tmp_path: Path) -> None:
    result = _pipeline_result(
        tmp_path / "report",
        brief="short",
        report_text="## \u6d77\u5916\u5e02\u573a\n\n???",
    )

    checks = ReviewAgent._artifact_checks(
        result,
        real=True,
        skip_llm=False,
        skip_charts=False,
        strict_overseas=False,
    )
    statuses = {item.name: item.status for item in checks}

    assert statuses["deepseek_length"] == "fail"
    assert statuses["text_encoding"] == "fail"


def test_agent_mock_preflight_writes_audit_files_without_ifind_login(tmp_path: Path) -> None:
    result = ReviewAgent(Settings(mock_mode=True), root_dir=tmp_path).run(
        date(2024, 1, 2),
        real=False,
        preflight_only=True,
    )

    assert result["status"] == "completed"
    assert Path(result["agent_report"]).is_file()
    assert Path(result["agent_summary"]).is_file()
    report = json.loads(Path(result["agent_report"]).read_text(encoding="utf-8"))
    assert report["mode"] == "mock"
    assert any(
        item["name"] == "ifind_preflight" and item["status"] == "skip" for item in report["checks"]
    )
