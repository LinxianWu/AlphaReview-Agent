"""Run one dated daily market review with explicit, redacted CLI status output."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date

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
    parser.add_argument(
        "--date",
        default=date.today().isoformat(),
        help="review date in ISO format (default: today)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="regenerate a dated review instead of reusing an existing one",
    )
    parser.add_argument("--skip-news", action="store_true", help="omit news collection")
    parser.add_argument(
        "--skip-llm",
        action="store_true",
        help="omit optional LLM polishing (recommended for cost-free runs)",
    )
    parser.add_argument("--skip-charts", action="store_true", help="omit chart rendering")
    parser.add_argument(
        "--mock",
        action="store_true",
        help="force deterministic local Mock mode regardless of environment configuration",
    )
    return parser


def run(argv: Sequence[str] | None = None) -> int:
    """Execute one review and print a compact status object with redaction."""

    args = build_parser().parse_args(argv)
    try:
        review_date = parse_date(args.date)
        settings = settings_for_mode(current_settings(), mock=True if args.mock else None)
        emit(
            {
                "status": "running",
                "stage": "starting",
                "mode": "mock" if settings.mock_mode else "real",
                "review_date": review_date.isoformat(),
                "message": (
                    "正在生成。真实模式会依次收集 iFind 行情、新闻、K线图并请求 DeepSeek；"
                    "首次运行通常需要数分钟，请勿关闭此窗口。"
                ),
            }
        )
        pipeline = build_pipeline(settings)
        emit(
            {
                "status": "running",
                "stage": "pipeline_running",
                "message": "数据采集与报告生成已开始，完成后会输出最终 JSON 结果。",
            }
        )
        result = pipeline.run(
            review_date,
            force=args.force,
            skip_news=args.skip_news,
            skip_llm=args.skip_llm,
            skip_charts=args.skip_charts,
            mock=settings.mock_mode,
        )
        emit(
            {
                "status": "ok",
                "mode": "mock" if settings.mock_mode else "real",
                "skip_news": args.skip_news,
                "skip_llm": args.skip_llm,
                "skip_charts": args.skip_charts,
                "result": compact_result(result),
            }
        )
        return 0
    except Exception as exc:
        emit(
            {
                "status": "failed",
                "error_type": type(exc).__name__,
                "message": str(exc),
            }
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(run())
