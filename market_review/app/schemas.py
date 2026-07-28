"""Shared immutable-ish transport schemas used across providers and services."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class SchemaModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Instrument(SchemaModel):
    code: str
    name: str
    market: str = "CN"
    asset_class: str = "index"
    source: str = "mock"
    is_active: bool = True


class SectorIndex(SchemaModel):
    code: str
    name: str
    sector_type: Literal["industry", "concept"]
    classification_level: str | None = None
    parent_code: str | None = None
    parent_name: str | None = None
    source: str = "mock"
    is_active: bool = True
    first_available_date: date | None = None
    last_available_date: date | None = None
    last_verified_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class OhlcvBar(SchemaModel):
    date: date
    code: str
    name: str | None = None
    open: float
    high: float
    low: float
    close: float
    pre_close: float | None = None
    volume: float | None = None
    amount: float | None = None
    turnover_rate: float | None = None
    pct_change: float | None = None
    amplitude: float | None = None
    source: str = "mock"
    retrieved_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    raw_indicator_name: str | None = None

    @field_validator(
        "open",
        "high",
        "low",
        "close",
        "pre_close",
        "volume",
        "amount",
        "turnover_rate",
        "pct_change",
        "amplitude",
    )
    @classmethod
    def finite_numbers(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("numeric market values must be finite")
        return value

    @model_validator(mode="after")
    def valid_ohlc(self) -> OhlcvBar:
        if self.low > min(self.open, self.close) or self.high < max(self.open, self.close):
            raise ValueError("OHLC values are inconsistent")
        if self.volume is not None and self.volume < 0:
            raise ValueError("volume cannot be negative")
        if self.amount is not None and self.amount < 0:
            raise ValueError("amount cannot be negative")
        return self


class Quote(SchemaModel):
    code: str
    name: str | None = None
    trade_date: date
    close: float | None = None
    pre_close: float | None = None
    pct_change: float | None = None
    volume: float | None = None
    amount: float | None = None
    source: str = "mock"
    retrieved_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class DataQualityIssue(SchemaModel):
    issue_type: str
    severity: Literal["info", "warning", "error"]
    message: str
    code: str | None = None
    trade_date: date | None = None
    field_name: str | None = None
    source: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class ProviderHealth(SchemaModel):
    provider: str
    available: bool
    mock_mode: bool = False
    capabilities: dict[str, bool] = Field(default_factory=dict)
    checked_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    message: str | None = None


class NewsItem(SchemaModel):
    news_id: str
    title: str
    source: str
    source_url: str
    published_at: datetime
    summary: str | None = None
    related_codes: list[str] = Field(default_factory=list)


class LlmResponse(SchemaModel):
    content: str
    model: str
    parsed_json: dict[str, Any] | None = None
    usage: dict[str, int | float] = Field(default_factory=dict)
    provider: str = "deepseek"
    is_mock: bool = False
