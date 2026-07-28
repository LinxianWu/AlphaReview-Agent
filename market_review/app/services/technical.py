"""OHLCV-only technical calculations with no look-ahead data dependency."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from math import isfinite, sqrt
from statistics import stdev
from typing import Any


def _records(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if hasattr(value, "to_dict"):
        try:
            items = value.to_dict(orient="records")
            if isinstance(items, list):
                return [dict(item) for item in items]
        except (TypeError, ValueError):
            pass
    if isinstance(value, Mapping):
        return [dict(value)]
    return [dict(item) if isinstance(item, Mapping) else dict(vars(item)) for item in value]


def _pick(row: Mapping[str, Any], *names: str) -> Any:
    lowered = {str(key).lower(): value for key, value in row.items()}
    for name in names:
        if name in row:
            return row[name]
        if name.lower() in lowered:
            return lowered[name.lower()]
    return None


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) else None


def _date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None:
        return None
    text = str(value).strip()
    for fmt in (None, "%Y%m%d", "%Y/%m/%d"):
        try:
            return (
                date.fromisoformat(text[:10])
                if fmt is None
                else datetime.strptime(text, fmt).date()
            )
        except ValueError:
            continue
    return None


def _round(value: float | None, digits: int = 4) -> float | None:
    return round(value, digits) if value is not None else None


@dataclass(frozen=True)
class TechnicalAnalysis:
    code: str | None
    as_of: date | None
    observations: int
    close: float | None
    moving_averages: dict[str, float | None]
    annualized_volatility_pct: float | None
    atr_14: float | None
    pivot: float | None
    supports: tuple[float, ...]
    resistances: tuple[float, ...]
    trend: str
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["as_of"] = self.as_of.isoformat() if self.as_of else None
        result["supports"] = list(self.supports)
        result["resistances"] = list(self.resistances)
        return result


class TechnicalAnalysisService:
    """Calculates all indicators from bars no later than the requested review date."""

    def analyze(
        self,
        rows: Any,
        *,
        code: str | None = None,
        as_of: date | datetime | str | None = None,
        windows: tuple[int, ...] = (5, 10, 20, 60),
        atr_window: int = 14,
        level_lookback: int = 60,
    ) -> TechnicalAnalysis:
        cutoff = _date(as_of)
        bars: list[dict[str, Any]] = []
        warnings: list[str] = []
        for row in _records(rows):
            bar_date = _date(_pick(row, "date", "trade_date", "datetime", "time"))
            if cutoff and (bar_date is None or bar_date > cutoff):
                continue
            parsed = {
                "date": bar_date,
                "open": _number(_pick(row, "open", "open_price")),
                "high": _number(_pick(row, "high", "high_price")),
                "low": _number(_pick(row, "low", "low_price")),
                "close": _number(_pick(row, "close", "close_price", "last")),
                "code": _pick(row, "code", "thscode", "symbol", "instrument"),
            }
            if any(parsed[name] is None for name in ("high", "low", "close")):
                warnings.append("Skipped a row with missing high, low, or close.")
                continue
            if parsed["low"] > parsed["high"] or parsed["close"] <= 0:
                warnings.append("Skipped an invalid OHLC row.")
                continue
            bars.append(parsed)
        bars.sort(key=lambda row: row["date"] or date.min)
        if not bars:
            return TechnicalAnalysis(
                code,
                cutoff,
                0,
                None,
                {f"ma_{window}": None for window in windows},
                None,
                None,
                None,
                (),
                (),
                "insufficient_data",
                tuple(dict.fromkeys(warnings + ["No valid bars are available."])),
            )

        inferred_code = code or (str(bars[-1]["code"]) if bars[-1]["code"] is not None else None)
        closes = [float(row["close"]) for row in bars]
        moving_averages: dict[str, float | None] = {}
        for window in windows:
            moving_averages[f"ma_{window}"] = (
                _round(sum(closes[-window:]) / window, 4) if len(closes) >= window else None
            )

        returns = [
            (closes[index] / closes[index - 1]) - 1.0
            for index in range(1, len(closes))
            if closes[index - 1] > 0
        ]
        volatility: float | None = None
        if len(returns) >= 2:
            volatility = _round(stdev(returns[-20:]) * sqrt(252) * 100.0, 4)
        else:
            warnings.append("At least three closing prices are required for volatility.")

        true_ranges: list[float] = []
        for index, row in enumerate(bars):
            high, low = float(row["high"]), float(row["low"])
            if index == 0:
                true_ranges.append(high - low)
            else:
                previous_close = float(bars[index - 1]["close"])
                true_ranges.append(
                    max(high - low, abs(high - previous_close), abs(low - previous_close))
                )
        atr = (
            _round(sum(true_ranges[-atr_window:]) / atr_window, 4)
            if len(true_ranges) >= atr_window
            else None
        )
        if atr is None:
            warnings.append(f"At least {atr_window} bars are required for ATR.")

        last = bars[-1]
        previous = bars[-2] if len(bars) > 1 else last
        pivot = _round(
            (float(previous["high"]) + float(previous["low"]) + float(previous["close"])) / 3.0, 4
        )
        trailing = bars[-min(level_lookback, len(bars)) :]
        supports, resistances = self._levels(trailing, float(last["close"]))
        ma20 = moving_averages.get("ma_20")
        ma60 = moving_averages.get("ma_60")
        if ma20 is not None and ma60 is not None:
            trend = (
                "up"
                if closes[-1] >= ma20 >= ma60
                else "down"
                if closes[-1] <= ma20 <= ma60
                else "range"
            )
        else:
            ma5 = moving_averages.get("ma_5")
            trend = (
                "up"
                if ma5 is not None and closes[-1] >= ma5
                else "down"
                if ma5 is not None
                else "insufficient_data"
            )

        return TechnicalAnalysis(
            inferred_code,
            last["date"],
            len(bars),
            _round(closes[-1], 4),
            moving_averages,
            volatility,
            atr,
            pivot,
            tuple(supports),
            tuple(resistances),
            trend,
            tuple(dict.fromkeys(warnings)),
        )

    @staticmethod
    def _levels(bars: list[dict[str, Any]], last_close: float) -> tuple[list[float], list[float]]:
        lows = [float(row["low"]) for row in bars]
        highs = [float(row["high"]) for row in bars]
        candidate_supports: list[float] = []
        candidate_resistances: list[float] = []
        for index in range(1, len(bars) - 1):
            if lows[index] <= lows[index - 1] and lows[index] <= lows[index + 1]:
                candidate_supports.append(lows[index])
            if highs[index] >= highs[index - 1] and highs[index] >= highs[index + 1]:
                candidate_resistances.append(highs[index])
        if not candidate_supports:
            candidate_supports.append(min(lows))
        if not candidate_resistances:
            candidate_resistances.append(max(highs))
        supports = sorted(
            {round(value, 4) for value in candidate_supports if value <= last_close}, reverse=True
        )[:3]
        resistances = sorted(
            {round(value, 4) for value in candidate_resistances if value >= last_close}
        )[:3]
        return supports, resistances

    calculate = analyze


def analyze_technical(rows: Any, **kwargs: Any) -> TechnicalAnalysis:
    return TechnicalAnalysisService().analyze(rows, **kwargs)
