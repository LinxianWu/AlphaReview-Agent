"""Deterministic, fully local market/news provider for development and tests."""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

import numpy as np
import pandas as pd

from ..exceptions import IFindEmptyDataError, IFindRequestError
from ..schemas import DataQualityIssue, Instrument, NewsItem, SectorIndex

NORMALIZED_COLUMNS = [
    "date",
    "code",
    "name",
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
    "source",
    "retrieved_at",
    "raw_indicator_name",
]

MockScenario = Literal[
    "normal", "quality_issues", "new_sector", "stale_quotes", "insufficient_history"
]


class MockProvider:
    """A deterministic stand-in which never reads credentials or makes network calls."""

    is_mock = True

    def __init__(
        self,
        *,
        seed: int = 20260722,
        as_of_date: date | None = None,
        history_days: int = 520,
        scenario: MockScenario = "normal",
    ) -> None:
        if history_days < 300:
            raise ValueError("MockProvider history_days must be at least 300")
        self.seed = seed
        self.as_of_date = as_of_date or date.today()
        self.history_days = history_days
        self.scenario = scenario
        # Pandas' timestamp stubs expose ``Any`` here; normalize through an ISO
        # string so this remains a concrete ``date`` at the provider boundary.
        self._calendar: list[date] = [
            date.fromisoformat(str(stamp)[:10])
            for stamp in pd.bdate_range(end=self.as_of_date, periods=history_days)
        ]
        self._bars: dict[str, pd.DataFrame] = {}
        self._logged_in = False
        self._instruments = self._make_instruments()
        self._sectors = self._make_sectors()

    def _make_instruments(self) -> list[Instrument]:
        return [
            Instrument(code="000001.SH", name="上证指数", market="CN", asset_class="a_share_core"),
            Instrument(code="399001.SZ", name="深证成指", market="CN", asset_class="a_share_core"),
            Instrument(code="399006.SZ", name="创业板指", market="CN", asset_class="a_share_core"),
            Instrument(code="000688.SH", name="科创50", market="CN", asset_class="a_share_core"),
            Instrument(code="000300.SH", name="沪深300", market="CN", asset_class="a_share_core"),
            Instrument(code="SPX.GI", name="标普500", market="US", asset_class="overseas"),
            Instrument(code="DJI.GI", name="道琼斯工业平均", market="US", asset_class="overseas"),
            Instrument(code="NDX.GI", name="纳斯达克100", market="US", asset_class="overseas"),
            Instrument(code="SOX.GI", name="费城半导体指数", market="US", asset_class="overseas"),
            Instrument(code="HSTECH.HI", name="恒生科技", market="HK", asset_class="overseas"),
            Instrument(code="AU.SHF", name="沪金", market="CN", asset_class="macro_asset"),
            Instrument(
                code="TL.CFE", name="30年期国债期货", market="CN", asset_class="macro_asset"
            ),
        ]

    def _make_sectors(self) -> list[SectorIndex]:
        now = datetime.now(UTC)
        items = [
            SectorIndex(
                code=f"IND.{number:03d}",
                name=f"模拟行业{number:03d}",
                sector_type="industry",
                source="mock",
                last_verified_at=now,
            )
            for number in range(1, 51)
        ]
        items.extend(
            SectorIndex(
                code=f"CON.{number:03d}",
                name=f"模拟概念{number:03d}",
                sector_type="concept",
                source="mock",
                last_verified_at=now,
            )
            for number in range(1, 101)
        )
        # A recently listed sector exercises history-insufficiency paths without
        # polluting normal rankings.
        items.append(
            SectorIndex(
                code="CON.NEW",
                name="模拟新概念",
                sector_type="concept",
                source="mock",
                first_available_date=self._calendar[-60],
                last_verified_at=now,
            )
        )
        return items

    def _seed_for(self, code: str) -> int:
        digest = hashlib.blake2b(f"{self.seed}:{code}".encode(), digest_size=8).digest()
        return int.from_bytes(digest, "big")

    def _name_for(self, code: str) -> str:
        for instrument in self._instruments:
            if instrument.code == code:
                return instrument.name
        for sector in self._sectors:
            if sector.code == code:
                return sector.name
        raise IFindRequestError(f"mock symbol is not configured: {code}")

    def _first_available(self, code: str) -> date:
        for sector in self._sectors:
            if sector.code == code and sector.first_available_date:
                return sector.first_available_date
        return self._calendar[0]

    def _daily_override(self, code: str, index: int) -> float | None:
        # Pin the latest complete mock session so ranking smoke tests are stable.
        if index != len(self._calendar) - 1:
            return None
        values = {
            "CON.001": 0.072,
            "IND.001": 0.067,
            "CON.002": 0.062,
            "CON.100": -0.073,
            "IND.050": -0.068,
            "CON.099": -0.064,
        }
        return values.get(code)

    def _bars_for(self, code: str) -> pd.DataFrame:
        if code in self._bars:
            return self._bars[code].copy()
        name = self._name_for(code)
        rng = np.random.default_rng(self._seed_for(code))
        start = self._first_available(code)
        rows: list[dict[str, Any]] = []
        previous = float(rng.uniform(80, 420))
        for index, trade_date in enumerate(self._calendar):
            if trade_date < start:
                continue
            change = self._daily_override(code, index)
            if change is None:
                change = float(np.clip(rng.normal(0.00025, 0.011), -0.032, 0.032))
            open_price = max(0.01, previous * (1 + float(rng.normal(0, 0.004))))
            close = max(0.01, previous * (1 + change))
            high = max(open_price, close) * (1 + float(rng.uniform(0.0005, 0.018)))
            low = min(open_price, close) * (1 - float(rng.uniform(0.0005, 0.018)))
            volume = float(rng.integers(2_000_000, 80_000_000))
            amount = volume * ((open_price + high + low + close) / 4)
            rows.append(
                {
                    "date": trade_date,
                    "code": code,
                    "name": name,
                    "open": round(open_price, 4),
                    "high": round(high, 4),
                    "low": round(low, 4),
                    "close": round(close, 4),
                    "pre_close": round(previous, 4),
                    "volume": volume,
                    "amount": round(amount, 2),
                    "turnover_rate": round(float(rng.uniform(0.2, 8.0)), 4),
                    "pct_change": round((close / previous - 1) * 100, 4),
                    "amplitude": round((high - low) / previous * 100, 4),
                    "source": "mock",
                    "retrieved_at": datetime.now(UTC),
                    "raw_indicator_name": "mock_ohlcv",
                }
            )
            previous = close
        frame = pd.DataFrame(rows, columns=NORMALIZED_COLUMNS)
        self._bars[code] = frame
        return frame.copy()

    def login(self) -> None:
        self._logged_in = True

    def logout(self) -> None:
        self._logged_in = False

    def __enter__(self) -> MockProvider:
        self.login()
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.logout()

    def list_instruments(self) -> list[Instrument]:
        return list(self._instruments)

    def get_history_quotes(
        self,
        codes: list[str],
        start_date: date,
        end_date: date,
        indicators: list[str],
        interval: str = "D",
        adjustment: str = "none",
    ) -> pd.DataFrame:
        del indicators, interval, adjustment
        if start_date > end_date:
            raise IFindRequestError("start_date must not be after end_date")
        frames = [self._bars_for(code) for code in codes]
        result = (
            pd.concat(frames, ignore_index=True)
            if frames
            else pd.DataFrame(columns=NORMALIZED_COLUMNS)
        )
        result = result.loc[(result["date"] >= start_date) & (result["date"] <= end_date)].copy()
        if self.scenario == "stale_quotes" and not result.empty:
            result.loc[result.index[-1], "date"] = result["date"].iloc[-1] - timedelta(days=5)
        if self.scenario == "quality_issues" and not result.empty:
            result.loc[result.index[-1], "high"] = result.loc[result.index[-1], "low"] * 0.9
        if result.empty:
            raise IFindEmptyDataError("mock provider has no rows for the requested date range")
        return result.sort_values(["date", "code"]).reset_index(drop=True)

    def get_realtime_quotes(self, codes: list[str], indicators: list[str]) -> pd.DataFrame:
        del indicators
        frames = [self._bars_for(code).tail(1) for code in codes]
        if not frames:
            raise IFindEmptyDataError("no mock symbols requested")
        return pd.concat(frames, ignore_index=True)[NORMALIZED_COLUMNS]

    def get_date_series(
        self, codes: list[str], indicators: list[str], start_date: date, end_date: date
    ) -> pd.DataFrame:
        return self.get_history_quotes(codes, start_date, end_date, indicators)

    def get_sector_universe(self) -> pd.DataFrame:
        return pd.DataFrame([sector.model_dump(mode="json") for sector in self._sectors])

    def get_sector_constituents(self, sector_code: str, trade_date: date) -> pd.DataFrame:
        self._name_for(sector_code)
        rng = np.random.default_rng(self._seed_for(f"constituents:{sector_code}"))
        return pd.DataFrame(
            [
                {
                    "sector_code": sector_code,
                    "trade_date": trade_date,
                    "code": f"{rng.integers(1, 999999):06d}.SZ",
                    "name": f"模拟成分股{item:02d}",
                    "weight": round(float(rng.uniform(0.5, 8)), 4),
                }
                for item in range(1, 11)
            ]
        )

    def get_trading_calendar(self, start_date: date, end_date: date, market: str) -> list[date]:
        del market
        return [item for item in self._calendar if start_date <= item <= end_date]

    def get_mock_news(self, trade_date: date | None = None) -> list[NewsItem]:
        target = trade_date or self._calendar[-1]
        timestamp = datetime.combine(target, datetime.min.time(), tzinfo=UTC) + timedelta(hours=10)
        return [
            NewsItem(
                news_id=f"mock-{target.isoformat()}-{index}",
                title=title,
                source="Mock Wire",
                source_url=f"https://example.invalid/mock/{index}",
                published_at=timestamp + timedelta(minutes=index),
                summary="模拟新闻，仅供本地演示。",
                related_codes=[code],
            )
            for index, (title, code) in enumerate(
                (
                    ("模拟行业动态", "IND.001"),
                    ("模拟概念跟踪", "CON.001"),
                    ("模拟海外市场观察", "SPX.GI"),
                ),
                start=1,
            )
        ]

    def get_data_quality_issues(self) -> list[DataQualityIssue]:
        if self.scenario == "stale_quotes":
            return [
                DataQualityIssue(
                    issue_type="stale_quote",
                    severity="warning",
                    message="模拟陈旧行情",
                    source="mock",
                )
            ]
        if self.scenario == "quality_issues":
            return [
                DataQualityIssue(
                    issue_type="invalid_ohlc",
                    severity="error",
                    message="模拟 OHLC 异常",
                    source="mock",
                )
            ]
        if self.scenario == "insufficient_history":
            return [
                DataQualityIssue(
                    issue_type="insufficient_history",
                    severity="warning",
                    message="模拟新指数历史不足",
                    code="CON.NEW",
                    source="mock",
                )
            ]
        return []

    def health_check(self) -> dict[str, Any]:
        return {
            "provider": "mock",
            "available": True,
            "mock_mode": True,
            "logged_in": self._logged_in,
            "scenario": self.scenario,
            "history_days": self.history_days,
        }
