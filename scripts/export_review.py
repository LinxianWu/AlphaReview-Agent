"""Export one saved review from its matching facts/report snapshot."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

try:
    from ._common import build_pipeline, current_settings, emit, inside_project, parse_date
except ImportError:  # pragma: no cover - direct execution path
    from _common import build_pipeline, current_settings, emit, inside_project, parse_date


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, help="review date in YYYY-MM-DD form")
    parser.add_argument("--format", choices=("docx", "pdf"), required=True)
    parser.add_argument("--output", help="optional output path beneath the project root")
    return parser


def _mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if hasattr(value, "to_dict"):
        result = value.to_dict()
        return result if isinstance(result, Mapping) else {}
    if hasattr(value, "model_dump"):
        result = value.model_dump(mode="json")
        return result if isinstance(result, Mapping) else {}
    return {}


def _snapshots(saved: Any) -> tuple[Any, Any]:
    """Support the pipeline's dict payload and repository ReviewRecord shape."""

    source = _mapping(saved)
    if source:
        facts = source.get("facts") or source.get("facts_snapshot")
        report = (
            source.get("report")
            or source.get("generated_report")
            or source.get("deterministic_report")
        )
        if facts is not None and report is not None:
            return facts, report
    version = getattr(saved, "version", None)
    review = getattr(saved, "review", None)
    if version is not None:
        facts = getattr(version, "facts_snapshot", None) or getattr(review, "facts", None)
        report = (
            getattr(version, "report_json", None)
            or getattr(version, "deterministic_report_json", None)
            or getattr(version, "llm_report_json", None)
        )
        if facts is not None and report is not None:
            return facts, report
    raise ValueError("saved review does not expose matching facts and report snapshots")


def _chart_paths(saved: Any) -> list[dict[str, str]]:
    """Resolve only durable PNGs from the saved chart snapshot.

    A later export must not fetch or regenerate market data.  It can use only
    the chart paths that were persisted with the matching facts/report version,
    and those files must still be inside this project.
    """

    source = _mapping(saved)
    charts = _mapping(source.get("charts") or source.get("charts_snapshot"))
    rows: list[dict[str, str]] = []
    candidates = charts.get("charts") or []
    if not isinstance(candidates, list):
        return rows
    for item in candidates:
        chart = _mapping(item)
        rendered = _mapping(chart.get("rendered"))
        png_value = rendered.get("png_path")
        if not png_value:
            continue
        try:
            png_path = inside_project(Path(str(png_value)))
        except ValueError:
            continue
        if png_path.is_file() and png_path.suffix.lower() == ".png":
            rows.append(
                {
                    "name": str(chart.get("name") or chart.get("code") or "K-line chart"),
                    "path": str(png_path),
                    "group": str(chart.get("group") or "未分组"),
                    "code": str(chart.get("code") or ""),
                    "technical": dict(chart.get("technical") or {}),
                }
            )
    return rows


def run(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        review_date = parse_date(args.date)
        pipeline = build_pipeline(current_settings())
        saved = pipeline.load_saved_review(review_date)
        facts, report = _snapshots(saved)
        chart_paths = _chart_paths(saved)
        default = Path("data") / "exports" / review_date.isoformat() / f"review.{args.format}"
        output = inside_project(args.output or default)
        from market_review.app.services.documents import DocumentExportService

        service = DocumentExportService()
        result = (
            service.export_docx(report, facts, output, chart_paths=chart_paths)
            if args.format == "docx"
            else service.export_pdf(report, facts, output, chart_paths=chart_paths)
        )
        payload = result.to_dict() if hasattr(result, "to_dict") else dict(result)
        payload["status"] = "ok" if payload.get("success") else "failed"
        if payload.get("path"):
            payload["path"] = str(
                Path(str(payload["path"])).resolve().relative_to(inside_project("."))
            )
        if payload.get("fallback_path"):
            payload["fallback_path"] = str(
                Path(str(payload["fallback_path"])).resolve().relative_to(inside_project("."))
            )
        emit(payload)
        return 0 if payload["status"] == "ok" else 1
    except Exception as exc:
        emit({"status": "failed", "error_type": type(exc).__name__, "message": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(run())
