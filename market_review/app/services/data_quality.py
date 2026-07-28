"""Local, deterministic validation for OHLCV and sector cross-section data."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from math import isfinite
from typing import Any


def _records(value: Any) -> list[dict[str, Any]]:
    """Convert common tabular inputs to plain records without requiring Pandas."""
    if value is None:
        return []
    if hasattr(value, "to_dict"):
        try:
            converted = value.to_dict(orient="records")
            if isinstance(converted, list):
                return [dict(item) for item in converted]
        except (TypeError, ValueError):
            pass
    if isinstance(value, Mapping):
        return [dict(value)]
    result: list[dict[str, Any]] = []
    for item in value:
        if isinstance(item, Mapping):
            result.append(dict(item))
        elif hasattr(item, "model_dump"):
            result.append(dict(item.model_dump()))
        elif hasattr(item, "dict"):
            result.append(dict(item.dict()))
        elif hasattr(item, "__dict__"):
            result.append(dict(vars(item)))
        else:
            raise TypeError(f"Unsupported record type: {type(item)!r}")
    return result


def _pick(row: Mapping[str, Any], *names: str) -> Any:
    lowered = {str(key).lower(): value for key, value in row.items()}
    for name in names:
        if name in row:
            return row[name]
        if name.lower() in lowered:
            return lowered[name.lower()]
    return None


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) else None


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None:
        return None
    text = str(value).strip()
    for parser in (date.fromisoformat,):
        try:
            return parser(text[:10])
        except ValueError:
            continue
    for pattern in ("%Y%m%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    return None


@dataclass(frozen=True)
class DataQualityIssue:
    code: str
    severity: str
    message: str
    row_index: int | None = None
    instrument: str | None = None
    field: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DataQualityReport:
    dataset: str
    checked_rows: int
    valid_rows: int
    issues: tuple[DataQualityIssue, ...] = field(default_factory=tuple)
    latest_date: date | None = None

    @property
    def errors(self) -> tuple[DataQualityIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity == "error")

    @property
    def warnings(self) -> tuple[DataQualityIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity == "warning")

    @property
    def is_valid(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "dataset": self.dataset,
            "checked_rows": self.checked_rows,
            "valid_rows": self.valid_rows,
            "is_valid": self.is_valid,
            "latest_date": self.latest_date.isoformat() if self.latest_date else None,
            "issues": [issue.to_dict() for issue in self.issues],
        }


class DataQualityService:
    """Validate data before it is allowed to influence a published report."""

    OHLC_FIELDS = {
        "open": ("open", "open_price"),
        "high": ("high", "high_price"),
        "low": ("low", "low_price"),
        "close": ("close", "close_price", "last"),
    }

    def assess_ohlcv(
        self,
        rows: Sequence[Mapping[str, Any]] | Any,
        *,
        as_of: date | datetime | str | None = None,
        max_staleness_days: int = 0,
        require_pre_close: bool = False,
        dataset: str = "ohlcv",
    ) -> DataQualityReport:
        records = _records(rows)
        issues: list[DataQualityIssue] = []
        valid_rows = 0
        parsed_dates: list[date] = []
        seen_dates: set[tuple[str, date]] = set()

        for index, row in enumerate(records):
            code = _pick(row, "code", "thscode", "symbol", "instrument")
            instrument = str(code) if code is not None else None
            row_has_error = False
            values: dict[str, float] = {}
            for canonical, aliases in self.OHLC_FIELDS.items():
                number = _number(_pick(row, *aliases))
                if number is None:
                    issues.append(
                        DataQualityIssue(
                            "missing_ohlc",
                            "error",
                            f"Missing or invalid {canonical}",
                            index,
                            instrument,
                            canonical,
                        )
                    )
                    row_has_error = True
                else:
                    values[canonical] = number

            bar_date = _as_date(_pick(row, "date", "trade_date", "time", "datetime"))
            if bar_date is None:
                issues.append(
                    DataQualityIssue(
                        "missing_date",
                        "error",
                        "Missing or invalid trade date",
                        index,
                        instrument,
                        "date",
                    )
                )
                row_has_error = True
            else:
                parsed_dates.append(bar_date)
                duplicate_key = (instrument or "", bar_date)
                if duplicate_key in seen_dates:
                    issues.append(
                        DataQualityIssue(
                            "duplicate_bar",
                            "error",
                            "Duplicate instrument/date bar",
                            index,
                            instrument,
                            "date",
                        )
                    )
                    row_has_error = True
                seen_dates.add(duplicate_key)

            if len(values) == 4:
                if values["low"] > min(values["open"], values["close"]) or values["high"] < max(
                    values["open"], values["close"]
                ):
                    issues.append(
                        DataQualityIssue(
                            "invalid_ohlc_range",
                            "error",
                            "Low/high do not contain open and close",
                            index,
                            instrument,
                        )
                    )
                    row_has_error = True
                if values["low"] > values["high"]:
                    issues.append(
                        DataQualityIssue(
                            "invalid_high_low",
                            "error",
                            "Low is greater than high",
                            index,
                            instrument,
                        )
                    )
                    row_has_error = True
                if any(number < 0 for number in values.values()):
                    issues.append(
                        DataQualityIssue(
                            "negative_price",
                            "error",
                            "OHLC prices cannot be negative",
                            index,
                            instrument,
                        )
                    )
                    row_has_error = True

            for field_name, aliases in {
                "volume": ("volume", "vol"),
                "amount": ("amount", "turnover", "value"),
            }.items():
                raw = _pick(row, *aliases)
                if raw is not None:
                    number = _number(raw)
                    # Volume/amount are optional (foreign benchmarks such as NDX.GI/SOX.GI
                    # carry none), matching the OhlcvBar schema where both are ``float | None``.
                    # A missing or unparseable value is treated as not-provided; only a real
                    # negative reading is a data-quality error.
                    if number is not None and number < 0:
                        issues.append(
                            DataQualityIssue(
                                "invalid_nonnegative_field",
                                "error",
                                f"Invalid {field_name}",
                                index,
                                instrument,
                                field_name,
                            )
                        )
                        row_has_error = True

            if require_pre_close:
                pre_close = _number(_pick(row, "pre_close", "prev_close", "previous_close"))
                if pre_close is None or pre_close <= 0:
                    issues.append(
                        DataQualityIssue(
                            "missing_pre_close",
                            "error",
                            "Missing or non-positive pre_close",
                            index,
                            instrument,
                            "pre_close",
                        )
                    )
                    row_has_error = True
            if not row_has_error:
                valid_rows += 1

        latest_date = max(parsed_dates) if parsed_dates else None
        expected_date = _as_date(as_of)
        if expected_date and latest_date:
            lag = (expected_date - latest_date).days
            if lag > max_staleness_days:
                issues.append(
                    DataQualityIssue(
                        "stale_data",
                        "error",
                        f"Latest bar is {lag} calendar day(s) behind {expected_date.isoformat()}",
                    )
                )
        elif expected_date and not latest_date:
            issues.append(
                DataQualityIssue(
                    "empty_or_undated", "error", "No dated rows available for freshness validation"
                )
            )
        if not records:
            issues.append(DataQualityIssue("empty_dataset", "error", "Dataset contains no rows"))

        return DataQualityReport(dataset, len(records), valid_rows, tuple(issues), latest_date)

    def assess_cross_section(
        self,
        rows: Sequence[Mapping[str, Any]] | Any,
        *,
        as_of: date | datetime | str | None = None,
        allowed_categories: Iterable[str] = ("industry", "concept"),
        dataset: str = "sector_cross_section",
    ) -> DataQualityReport:
        records = _records(rows)
        allowed = {str(item).strip().lower() for item in allowed_categories}
        category_aliases = {
            "industry": "industry",
            "concept": "concept",
            "行业": "industry",
            "概念": "concept",
        }
        issues: list[DataQualityIssue] = []
        valid_rows = 0
        dates: list[date] = []
        seen_codes: set[str] = set()
        expected_date = _as_date(as_of)

        for index, row in enumerate(records):
            row_has_error = False
            code = _pick(row, "code", "sector_code", "thscode", "symbol")
            code_text = str(code).strip() if code is not None else ""
            if not code_text:
                issues.append(
                    DataQualityIssue(
                        "missing_code", "error", "Missing sector code", index, field="code"
                    )
                )
                row_has_error = True
            elif code_text in seen_codes:
                issues.append(
                    DataQualityIssue(
                        "duplicate_code", "error", "Duplicate sector code", index, code_text, "code"
                    )
                )
                row_has_error = True
            seen_codes.add(code_text)

            raw_category = (
                str(_pick(row, "category", "sector_type", "type", "kind") or "").strip().lower()
            )
            category = category_aliases.get(raw_category, raw_category)
            if category not in allowed:
                issues.append(
                    DataQualityIssue(
                        "unsupported_category",
                        "error",
                        "Only configured sector categories may be ranked",
                        index,
                        code_text,
                        "category",
                    )
                )
                row_has_error = True

            close = _number(_pick(row, "close", "last", "close_price"))
            pre_close = _number(_pick(row, "pre_close", "prev_close", "previous_close"))
            if close is None or close <= 0:
                issues.append(
                    DataQualityIssue(
                        "invalid_close",
                        "error",
                        "Missing or non-positive close",
                        index,
                        code_text,
                        "close",
                    )
                )
                row_has_error = True
            if pre_close is None or pre_close <= 0:
                issues.append(
                    DataQualityIssue(
                        "missing_pre_close",
                        "error",
                        "Missing or non-positive pre_close",
                        index,
                        code_text,
                        "pre_close",
                    )
                )
                row_has_error = True

            row_date = _as_date(_pick(row, "date", "trade_date", "as_of_date"))
            if row_date:
                dates.append(row_date)
                if expected_date and row_date != expected_date:
                    issues.append(
                        DataQualityIssue(
                            "stale_cross_section_row",
                            "error",
                            "Cross-section row date does not match review date",
                            index,
                            code_text,
                            "date",
                        )
                    )
                    row_has_error = True
            elif expected_date:
                issues.append(
                    DataQualityIssue(
                        "missing_date",
                        "error",
                        "Missing date for dated cross-section",
                        index,
                        code_text,
                        "date",
                    )
                )
                row_has_error = True
            if not row_has_error:
                valid_rows += 1

        if not records:
            issues.append(DataQualityIssue("empty_dataset", "error", "Dataset contains no rows"))
        return DataQualityReport(
            dataset, len(records), valid_rows, tuple(issues), max(dates) if dates else None
        )

    # A concise alias used by orchestration code that has already selected the data kind.
    validate_ohlcv = assess_ohlcv
    validate_cross_section = assess_cross_section


def assess_ohlcv(rows: Any, **kwargs: Any) -> DataQualityReport:
    return DataQualityService().assess_ohlcv(rows, **kwargs)


def assess_cross_section(rows: Any, **kwargs: Any) -> DataQualityReport:
    return DataQualityService().assess_cross_section(rows, **kwargs)
