"""Verify a mock or explicitly configured real iFind path without exposing credentials."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date, timedelta

try:  # Supports both ``python scripts/...`` and ``python -m scripts...``.
    from ._common import (
        build_market_provider,
        current_settings,
        emit,
        parse_date,
        settings_for_mode,
    )
except ImportError:  # pragma: no cover - exercised by direct script execution
    from _common import (
        build_market_provider,
        current_settings,
        emit,
        parse_date,
        settings_for_mode,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--real",
        action="store_true",
        help="verify a direct real iFind connection",
    )
    mode.add_argument(
        "--mock", action="store_true", help="run the deterministic local verification (default)"
    )
    parser.add_argument(
        "--date", default=date.today().isoformat(), help="target date in YYYY-MM-DD form"
    )
    parser.add_argument(
        "--code",
        help=(
            "explicit health-check code; required for real mode when "
            "IFIND_HEALTHCHECK_CODE is unset"
        ),
    )
    return parser


def run(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    target = parse_date(args.date)
    real = bool(args.real)
    settings = settings_for_mode(current_settings(), mock=not real)
    provider = None
    try:
        provider = build_market_provider(settings, real=real, as_of_date=target)
        provider.login()
        health = provider.health_check()
        if real:
            code = args.code or settings.ifind_healthcheck_code
            if not code:
                raise RuntimeError(
                    "real verification requires --code or IFIND_HEALTHCHECK_CODE; "
                    "no vendor code is guessed"
                )
        else:
            instruments = provider.list_instruments()
            if not instruments:
                raise RuntimeError("mock provider returned no instruments")
            code = args.code or instruments[0].code
        frame = provider.get_history_quotes(
            [code],
            start_date=target - timedelta(days=10),
            end_date=target,
            indicators=["open", "high", "low", "close", "volume", "amount"],
        )
        from market_review.app.services.data_quality import DataQualityService

        quality = DataQualityService().assess_ohlcv(
            frame, as_of=frame["date"].max(), max_staleness_days=0
        )
        emit(
            {
                "status": "ok" if quality.is_valid else "failed",
                "mode": "real" if real else "mock",
                "provider": {
                    key: health.get(key) for key in ("provider", "available", "mock_mode")
                },
                "code": code,
                "rows": int(len(frame)),
                "latest_date": str(frame["date"].max()) if not frame.empty else None,
                "data_quality": quality.to_dict(),
            }
        )
        return 0 if quality.is_valid else 1
    except Exception as exc:
        emit(
            {
                "status": "failed",
                "mode": "real" if real else "mock",
                "error_type": type(exc).__name__,
                "message": str(exc),
            }
        )
        return 2 if real and not settings.ifind_credentials_configured else 1
    finally:
        if provider is not None:
            try:
                provider.logout()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(run())
