"""Probe iFind availability for the overseas indexes used in a daily review.

This script signs in with credentials already stored in the local ``.env`` file.
It never prints credentials, request headers, or raw provider payloads.  It reports
only whether the requested target session has complete OHLC and, when available,
the normalized final bar needed for the report.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date, timedelta
from typing import Any

try:  # Supports both ``python scripts/...`` and ``python -m scripts...``.
    from ._common import current_settings, emit, parse_date
except ImportError:  # pragma: no cover - exercised by direct script execution
    from _common import current_settings, emit, parse_date

from market_review.app.logging_config import redact_sensitive_data
from market_review.app.providers.ifind_sdk import IFindClient

_OVERNIGHT_US_CODES = ("SPX.GI", "DJI.GI", "NDX.GI", "SOX.GI")
_SAME_DAY_HK_CODES = ("HSTECH.HI",)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--review-date",
        default=date.today().isoformat(),
        help="A 股复盘日期（YYYY-MM-DD）；美股自动取此前最近一个完成交易日。",
    )
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=10,
        help="为识别目标日及 K 线完整性向前查询的自然日数（默认 10）。",
    )
    return parser


def _as_date(value: Any) -> date:
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _latest_completed_us_session(client: IFindClient, review_date: date) -> date:
    fallback = review_date - timedelta(days=1)
    while fallback.weekday() >= 5:
        fallback -= timedelta(days=1)
    try:
        calendar = client.get_trading_calendar(
            review_date - timedelta(days=14), review_date - timedelta(days=1), "US"
        )
        completed = [_as_date(item) for item in calendar if _as_date(item) < review_date]
        return max(completed) if completed else fallback
    except Exception:
        # The pipeline follows this same fail-safe calendar rule. The eventual OHLC
        # date equality check below still prevents a stale US bar from being accepted.
        return fallback


def _probe_one(client: IFindClient, code: str, target_date: date, lookback_days: int) -> dict[str, Any]:
    try:
        frame = client.get_index_date_series_quotes(
            [code], target_date - timedelta(days=lookback_days), target_date
        )
        if frame.empty:
            return {"code": code, "available": False, "reason": "iFind returned no normalized OHLC rows"}
        local = frame.copy()
        local["date"] = local["date"].map(_as_date)
        row = local.loc[local["date"] == target_date]
        if row.empty:
            latest = max(local["date"])
            return {
                "code": code,
                "available": False,
                "reason": "no complete OHLC on target session",
                "latest_returned_date": latest.isoformat(),
                "target_date": target_date.isoformat(),
            }
        item = row.sort_values("date").iloc[-1]
        values: dict[str, float] = {}
        for field in ("open", "high", "low", "close"):
            value = item.get(field)
            if value is None:
                return {"code": code, "available": False, "reason": f"missing {field}", "target_date": target_date.isoformat()}
            values[field] = round(float(value), 6)
        return {
            "code": code,
            "available": True,
            "target_date": target_date.isoformat(),
            "latest_returned_date": max(local["date"]).isoformat(),
            "ohlc": values,
            "rows_in_window": int(len(local.index)),
            "source": str(frame.attrs.get("adapter") or "ifind"),
        }
    except Exception as exc:  # noqa: BLE001 - diagnostics must continue across codes
        return {
            "code": code,
            "available": False,
            "target_date": target_date.isoformat(),
            "error_type": type(exc).__name__,
            "reason": str(redact_sensitive_data(str(exc)))[:300],
        }


def run(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.lookback_days < 1 or args.lookback_days > 60:
        raise SystemExit("--lookback-days must be between 1 and 60")
    review_date = parse_date(args.review_date)
    client = IFindClient(current_settings())
    try:
        client.login()
        us_as_of = _latest_completed_us_session(client, review_date)
        probes = [
            _probe_one(client, code, us_as_of, args.lookback_days) for code in _OVERNIGHT_US_CODES
        ]
        probes.extend(
            _probe_one(client, code, review_date, args.lookback_days) for code in _SAME_DAY_HK_CODES
        )
        unavailable = [item["code"] for item in probes if not item["available"]]
        emit(
            {
                "status": "ok" if not unavailable else "completed_with_gaps",
                "review_date": review_date.isoformat(),
                "us_overnight_as_of": us_as_of.isoformat(),
                "hong_kong_as_of": review_date.isoformat(),
                "probes": probes,
                "unavailable_codes": unavailable,
                "next_action": (
                    "iFind 已提供全部目标日完整 OHLC。"
                    if not unavailable
                    else "仅缺失代码需要向 iFind 确认正确证券代码或数据权限；不要用旧值、ETF、替代指数或第三方行情补图。"
                ),
            }
        )
        return 0 if not unavailable else 1
    except Exception as exc:  # noqa: BLE001
        emit(
            {
                "status": "failed",
                "error_type": type(exc).__name__,
                "message": str(redact_sensitive_data(str(exc)))[:300],
            }
        )
        return 2
    finally:
        try:
            client.logout()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(run())
