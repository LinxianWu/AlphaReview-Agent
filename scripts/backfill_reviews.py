"""Backfill saved reviews with deterministic output by default and no silent LLM spend."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date, timedelta

try:
    from ._common import (
        build_pipeline,
        compact_result,
        current_settings,
        emit,
        parse_date,
        settings_for_mode,
    )
except ImportError:  # pragma: no cover - direct execution path
    from _common import (
        build_pipeline,
        compact_result,
        current_settings,
        emit,
        parse_date,
        settings_for_mode,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date", required=True, help="inclusive ISO date")
    parser.add_argument("--end-date", required=True, help="inclusive ISO date")
    parser.add_argument(
        "--force", action="store_true", help="allow the pipeline to regenerate an existing date"
    )
    parser.add_argument("--skip-news", action="store_true")
    parser.add_argument("--skip-charts", action="store_true")
    parser.add_argument(
        "--with-llm", action="store_true", help="opt in to LLM generation for every requested date"
    )
    parser.add_argument(
        "--confirm-llm",
        action="store_true",
        help="required with --with-llm because it calls the configured model",
    )
    parser.add_argument("--mock", action="store_true", help="force Mock mode")
    parser.add_argument(
        "--real",
        action="store_true",
        help="force direct real iFind mode",
    )
    parser.add_argument("--fail-fast", action="store_true")
    return parser


def _dates(start: date, end: date) -> list[date]:
    result: list[date] = []
    current = start
    while current <= end:
        result.append(current)
        current += timedelta(days=1)
    return result


def run(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.mock and args.real:
        emit(
            {
                "status": "failed",
                "error_type": "ArgumentError",
                "message": "--mock and --real are mutually exclusive",
            }
        )
        return 2
    if args.with_llm and not args.confirm_llm:
        emit(
            {
                "status": "confirmation_required",
                "message": (
                    "historical backfill disables LLM by default; rerun with "
                    "--with-llm --confirm-llm after reviewing cost controls"
                ),
            }
        )
        return 2
    try:
        start, end = parse_date(args.start_date), parse_date(args.end_date)
        if start > end:
            raise ValueError("start-date must not be after end-date")
        configured_mock = True if args.mock else False if args.real else None
        settings = settings_for_mode(current_settings(), mock=configured_mock)
        pipeline = build_pipeline(settings)
        successes: list[dict[str, object]] = []
        failures: list[dict[str, object]] = []
        for target in _dates(start, end):
            try:
                output = pipeline.run(
                    target,
                    force=args.force,
                    skip_news=args.skip_news,
                    skip_llm=not args.with_llm,
                    skip_charts=args.skip_charts,
                    mock=settings.mock_mode,
                )
                successes.append({"review_date": target.isoformat(), **compact_result(output)})
            except Exception as exc:
                failures.append(
                    {
                        "review_date": target.isoformat(),
                        "error_type": type(exc).__name__,
                        "message": str(exc),
                    }
                )
                if args.fail_fast:
                    break
        emit(
            {
                "status": "ok" if not failures else "partial_failure",
                "mode": "mock" if settings.mock_mode else "real",
                "llm_enabled": args.with_llm,
                "requested_dates": len(_dates(start, end)),
                "completed": len(successes),
                "failed": len(failures),
                "results": successes,
                "failures": failures,
            }
        )
        return 0 if not failures else 1
    except Exception as exc:
        emit({"status": "failed", "error_type": type(exc).__name__, "message": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(run())
