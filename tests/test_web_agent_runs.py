"""Tests for the local Review Agent audit index."""

from __future__ import annotations

import json
from pathlib import Path

from market_review.app import web


def test_agent_run_view_counts_checks_and_hides_unserved_assets(tmp_path: Path) -> None:
    view = web._agent_run_view(
        {
            "agent_version": "1.1",
            "review_date": "2026-07-24",
            "checked_at": "2026-07-24T08:00:00+00:00",
            "mode": "real",
            "status": "completed_with_warnings",
            "checks": [
                {"name": "ifind_login", "status": "pass", "message": "ok"},
                {"name": "sp500_history", "status": "warn", "message": "empty"},
            ],
            "pipeline_result": {"assets": {"docx": str(tmp_path / "outside.docx")}},
        }
    )

    assert view["counts"] == {"pass": 1, "warn": 1, "fail": 0, "skip": 0}
    assert view["assets"]["docx"] is None
    assert view["review_date"] == "2026-07-24"


def test_read_agent_document_rejects_path_outside_agent_root(tmp_path: Path) -> None:
    path = tmp_path / "agent_report.json"
    path.write_text(json.dumps({"status": "completed"}), encoding="utf-8")

    assert web._read_agent_document(path) is None
