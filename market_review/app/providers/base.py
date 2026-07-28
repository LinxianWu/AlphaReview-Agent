"""Provider contracts used by services; implementations remain synchronous for SDK safety."""

from __future__ import annotations

from datetime import date
from typing import Any, Protocol

import pandas as pd

from ..schemas import Instrument, LlmResponse


class MarketDataProvider(Protocol):
    is_mock: bool

    def login(self) -> None: ...
    def logout(self) -> None: ...
    def list_instruments(self) -> list[Instrument]: ...
    def get_history_quotes(
        self,
        codes: list[str],
        start_date: date,
        end_date: date,
        indicators: list[str],
        interval: str = "D",
        adjustment: str = "none",
    ) -> pd.DataFrame: ...
    def get_realtime_quotes(self, codes: list[str], indicators: list[str]) -> pd.DataFrame: ...
    def get_date_series(
        self, codes: list[str], indicators: list[str], start_date: date, end_date: date
    ) -> pd.DataFrame: ...
    def get_sector_universe(self) -> pd.DataFrame: ...
    def get_sector_constituents(self, sector_code: str, trade_date: date) -> pd.DataFrame: ...
    def get_trading_calendar(self, start_date: date, end_date: date, market: str) -> list[date]: ...
    def health_check(self) -> dict[str, Any]: ...


class LlmProvider(Protocol):
    is_mock: bool

    def generate_report(
        self,
        facts_json: dict[str, Any],
        deterministic_draft: str,
        *,
        model: str | None = None,
        require_json: bool = True,
    ) -> LlmResponse: ...
    def health_check(self) -> dict[str, Any]: ...
