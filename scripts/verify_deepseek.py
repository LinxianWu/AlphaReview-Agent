"""Verify the mock LLM path by default; real network verification is opt-in."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date

try:
    from ._common import current_settings, emit, settings_for_mode
except ImportError:  # pragma: no cover - direct execution path
    from _common import current_settings, emit, settings_for_mode


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--real", action="store_true", help="use the configured real DeepSeek endpoint"
    )
    mode.add_argument(
        "--mock", action="store_true", help="use the deterministic local verification (default)"
    )
    parser.add_argument(
        "--allow-network",
        action="store_true",
        help="acknowledge that real verification sends a minimal request and may incur a charge",
    )
    parser.add_argument(
        "--date",
        default=date.today().isoformat(),
        help="review date for the minimal structured fact payload",
    )
    return parser


def run(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    real = bool(args.real)
    settings = settings_for_mode(current_settings(), mock=not real)
    try:
        if real and not args.allow_network:
            raise RuntimeError("real DeepSeek verification requires --allow-network")
        if real and not settings.deepseek_configured:
            raise RuntimeError("real DeepSeek verification requires DEEPSEEK_API_KEY")
        if real:
            from market_review.app.providers.llm import DeepSeekClient

            provider = DeepSeekClient(settings)
        else:
            from market_review.app.providers.llm import MockLlmProvider

            provider = MockLlmProvider()
        facts = {
            "review_date": args.date,
            "market": [],
            "ranking": {"top_gainers": [], "top_losers": []},
            "data_quality": {"is_valid": True},
        }
        response = provider.generate_report(
            facts,
            "仅基于已提供的事实输出简短、可校验的市场摘要。",
            model=settings.deepseek_model_fast,
            require_json=True,
        )
        parsed = response.parsed_json if isinstance(response.parsed_json, dict) else {}
        emit(
            {
                "status": "ok",
                "mode": "real" if real else "mock",
                "provider": response.provider,
                "model": response.model,
                "is_mock": response.is_mock,
                "json_object": bool(parsed),
                "response_fields": sorted(parsed.keys()),
                "usage": response.usage,
                "note": "response content and reasoning content are intentionally omitted",
            }
        )
        return 0
    except Exception as exc:
        emit(
            {
                "status": "failed",
                "mode": "real" if real else "mock",
                "error_type": type(exc).__name__,
                "message": str(exc),
            }
        )
        return 2 if real else 1


if __name__ == "__main__":
    raise SystemExit(run())
