"""Refresh the sector universe through an explicit provider and atomically save CSV."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date

try:
    from ._common import (
        build_market_provider,
        current_settings,
        emit,
        inside_project,
        parse_date,
        settings_for_mode,
    )
except ImportError:  # pragma: no cover - direct execution path
    from _common import (
        build_market_provider,
        current_settings,
        emit,
        inside_project,
        parse_date,
        settings_for_mode,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--real", action="store_true", help="use direct iFind collection")
    mode.add_argument(
        "--mock", action="store_true", help="use the deterministic mock universe (default)"
    )
    parser.add_argument(
        "--date", default=date.today().isoformat(), help="as-of date used by mock mode"
    )
    parser.add_argument(
        "--output",
        default="data/reference/sector_universe.csv",
        help="CSV path beneath the project root",
    )
    return parser


def run(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    real = bool(args.real)
    target = parse_date(args.date)
    settings = settings_for_mode(current_settings(), mock=not real)
    provider = None
    try:
        provider = build_market_provider(settings, real=real, as_of_date=target)
        provider.login()
        universe = provider.get_sector_universe()
        required = {"code", "name"}
        missing = sorted(required.difference(universe.columns))
        if missing:
            raise RuntimeError(f"sector universe is missing required columns: {','.join(missing)}")
        project_root = inside_project(".")
        output = inside_project(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_suffix(output.suffix + ".tmp")
        universe.to_csv(temporary, index=False, encoding="utf-8-sig")
        temporary.replace(output)
        types = (
            universe["sector_type"].value_counts().to_dict()
            if "sector_type" in universe.columns
            else {}
        )
        emit(
            {
                "status": "ok",
                "mode": "real" if real else "mock",
                "output": str(output.relative_to(project_root)),
                "rows": int(len(universe)),
                "sector_types": {str(key): int(value) for key, value in types.items()},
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
        return 1
    finally:
        if provider is not None:
            try:
                provider.logout()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(run())
