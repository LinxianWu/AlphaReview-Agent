"""Probe and record iFind SDK/account capabilities without exposing credentials."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date

try:  # Supports both ``python scripts/...`` and ``python -m scripts...``.
    from ._common import current_settings, emit, inside_project, parse_date
except ImportError:  # pragma: no cover - exercised by direct script execution
    from _common import current_settings, emit, inside_project, parse_date


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--no-login",
        action="store_true",
        help="only detect installed SDK functions; do not log in or run live probes",
    )
    parser.add_argument(
        "--date", default=date.today().isoformat(), help="as-of date used by live probes"
    )
    parser.add_argument(
        "--output",
        default="data/reference/ifind_capabilities.json",
        help="capability report path beneath the project root",
    )
    return parser


def run(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    target = parse_date(args.date)
    settings = current_settings()
    try:
        from market_review.app.services.ifind_capability import IFindCapabilityService

        service = IFindCapabilityService(settings)
        report = service.probe(login=not args.no_login, as_of=target)
        output = inside_project(args.output)
        service.write_report(report, output)
        verified = sorted(
            item.key for item in report.capabilities if item.verified
        )
        available_only = sorted(
            item.key for item in report.capabilities if item.available and not item.verified
        )
        emit(
            {
                "status": "ok",
                "sdk_available": report.sdk_available,
                "login_success": report.login_success,
                "verified": verified,
                "available_unverified": available_only,
                "output": str(output.relative_to(inside_project("."))),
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
