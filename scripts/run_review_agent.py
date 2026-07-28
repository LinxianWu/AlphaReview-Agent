"""运行可审计的每日复盘 Agent。"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date

try:
    from ._common import current_settings, emit, parse_date
except ImportError:  # pragma: no cover
    from _common import current_settings, emit, parse_date

from market_review.app.services.review_agent import ReviewAgent


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", default=date.today().isoformat(), help="复盘日期 YYYY-MM-DD")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--real", action="store_true", help="使用真实 iFind 和 DeepSeek")
    mode.add_argument("--mock", action="store_true", help="使用确定性模拟数据")
    parser.add_argument("--preflight-only", action="store_true", help="只检查接口与配置")
    parser.add_argument("--force", action="store_true", help="强制生成新版本")
    parser.add_argument("--skip-news", action="store_true", help="跳过新闻采集")
    parser.add_argument("--skip-llm", action="store_true", help="跳过大模型研判")
    parser.add_argument("--skip-charts", action="store_true", help="跳过 K 线图生成")
    parser.add_argument("--strict-overseas", action="store_true", help="海外指数取数失败时阻断运行")
    return parser


def run(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = current_settings()
    real = args.real or (not args.mock and not settings.mock_mode)
    try:
        result = ReviewAgent(settings).run(
            parse_date(args.date),
            real=real,
            preflight_only=args.preflight_only,
            force=args.force,
            skip_news=args.skip_news,
            skip_llm=args.skip_llm,
            skip_charts=args.skip_charts,
            strict_overseas=args.strict_overseas,
        )
        emit(
            {
                "status": result["status"],
                "review_date": result["review_date"],
                "mode": result["mode"],
                "agent_report": result["agent_report"],
                "agent_summary": result["agent_summary"],
            }
        )
        return 1 if result["status"] == "failed" else 0
    except Exception as exc:  # noqa: BLE001
        emit({"status": "failed", "error_type": type(exc).__name__, "message": str(exc)[:500]})
        return 1


if __name__ == "__main__":
    raise SystemExit(run())
