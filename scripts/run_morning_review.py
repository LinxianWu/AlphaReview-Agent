"""Generate the prior A-share session's real review at the Beijing morning open.

The report date is the preceding verified mainland-China trading day.  Its US
market section is allowed to include that same local US session, which closes
overnight before the 07:30 Asia/Shanghai run.  No credentials are printed.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

try:
    from ._common import build_market_provider, current_settings, emit, parse_date
except ImportError:  # pragma: no cover - direct script execution
    from _common import build_market_provider, current_settings, emit, parse_date

from market_review.app.services.review_agent import ReviewAgent


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def resolve_prior_cn_trading_day(provider: Any, execution_date: date) -> date | None:
    """Return the previous China session only when today is a China trading day.

    This prevents a public holiday from silently regenerating an old report.
    """

    calendar = provider.get_trading_calendar(
        execution_date - timedelta(days=35), execution_date, "CN"
    )
    sessions = sorted({_as_date(item) for item in calendar})
    if execution_date not in sessions:
        return None
    prior_sessions = [item for item in sessions if item < execution_date]
    if not prior_sessions:
        raise RuntimeError("no preceding China trading day was returned by iFind")
    return prior_sessions[-1]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--execution-date",
        help="scheduled local date in YYYY-MM-DD form; defaults to Asia/Shanghai today",
    )
    parser.add_argument(
        "--preflight-only", action="store_true", help="verify inputs without generating a report"
    )
    parser.add_argument(
        "--no-force", dest="force", action="store_false", help="reuse an existing same-date report"
    )
    parser.set_defaults(force=True)
    return parser


def run(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = current_settings()
    execution_date = (
        parse_date(args.execution_date)
        if args.execution_date
        else datetime.now(ZoneInfo(settings.app_timezone)).date()
    )
    provider = None
    try:
        provider = build_market_provider(settings, real=True, as_of_date=execution_date)
        with provider:
            target = resolve_prior_cn_trading_day(provider, execution_date)
        if target is None:
            emit(
                {
                    "status": "skipped",
                    "execution_date": execution_date.isoformat(),
                    "message": "today_is_not_a_china_trading_day",
                }
            )
            return 0
        result = ReviewAgent(settings).run(
            target,
            real=True,
            preflight_only=args.preflight_only,
            force=args.force,
            include_same_day_us=True,
        )
        emit(
            {
                "status": result["status"],
                "execution_date": execution_date.isoformat(),
                "review_date": target.isoformat(),
                "mode": result["mode"],
                "agent_report": result["agent_report"],
                "agent_summary": result["agent_summary"],
                "us_session_rule": "same_local_date_when_verified_closed",
            }
        )
        return 1 if result["status"] == "failed" else 0
    except Exception as exc:  # noqa: BLE001
        emit(
            {
                "status": "failed",
                "execution_date": execution_date.isoformat(),
                "error_type": type(exc).__name__,
                "message": str(exc)[:500],
            }
        )
        return 1
    finally:
        if provider is not None:
            try:
                provider.logout()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(run())
