"""Shared pytest policy and fixtures for the market-review application."""

from __future__ import annotations

from datetime import date, timedelta

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-integration",
        action="store_true",
        default=False,
        help="run tests that can make real external-provider calls",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Keep real-provider tests opt-in even when a developer has credentials locally."""
    if config.getoption("--run-integration"):
        return
    skip_external = pytest.mark.skip(
        reason="integration tests are disabled by default; pass --run-integration"
    )
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip_external)


@pytest.fixture
def sample_ohlcv() -> list[dict[str, object]]:
    """A compact, internally consistent OHLCV history with known indicator values."""
    start = date(2024, 1, 1)
    rows: list[dict[str, object]] = []
    for offset, close in enumerate((10, 11, 12, 13, 14, 15)):
        rows.append(
            {
                "date": (start + timedelta(days=offset)).isoformat(),
                "code": "UNIT.TEST",
                "open": close,
                "high": close + 1,
                "low": close - 1,
                "close": close,
                "pre_close": close - 1 if offset else close,
                "volume": 1000 + offset,
                "amount": 10000 + offset,
            }
        )
    return rows
