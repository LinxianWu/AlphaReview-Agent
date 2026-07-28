"""Fail-safe adapter for the optional, authorised iFinDPy SDK.

Only SDK symbols observed in the local installation are detected dynamically.
Calls whose vendor signatures are not verified (sector discovery, constituents,
and date series) require injected adapters instead of guessed requests.
"""

from __future__ import annotations

import importlib
import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from types import ModuleType
from typing import Any, cast

import pandas as pd

from ..config import Settings
from ..exceptions import (
    IFindDataNormalizationError,
    IFindDuplicateLoginError,
    IFindEmptyDataError,
    IFindLoginError,
    IFindPermissionError,
    IFindRequestError,
    IFindSdkUnavailableError,
    ProviderError,
    SectorUniverseError,
)
from ..logging_config import redact_sensitive_data
from ..schemas import DataQualityIssue
from .mock import NORMALIZED_COLUMNS

logger = logging.getLogger("market_review.ifind")

KNOWN_SDK_SYMBOLS = (
    "THS_iFinDLogin",
    "THS_iFinDLogout",
    "THS_HQ",
    "THS_RQ",
    "THS_DS",
    "THS_BD",
    "THS_DateQuery",
)
_HEALTHCHECK_INDICATORS = (
    "open",
    "high",
    "low",
    "close",
    "pre_close",
    "volume",
    "amount",
)
_COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "date": ("date", "time", "datetime", "trade_date", "tradedate"),
    "code": ("code", "thscode", "ths_code", "security_code", "symbol"),
    "name": ("name", "security_name", "sec_name"),
    "open": ("open",),
    "high": ("high",),
    "low": ("low",),
    "close": ("close",),
    "pre_close": ("pre_close", "preclose", "prev_close", "previous_close"),
    "volume": ("volume", "vol"),
    "amount": ("amount", "turnover_amount", "turnover_value"),
    "turnover_rate": ("turnover_rate", "turnoverrate"),
    "pct_change": ("pct_change", "pctchange", "change_ratio", "pchange"),
    "amplitude": ("amplitude", "swing"),
}

# iFind's THS_HQ indicator identifiers differ from this project's canonical snake_case
# field names.  Verified live (2026-07-22): requesting ``pre_close`` yields a null column,
# while ``preClose`` returns the previous close for both broad indices (``000001.SH``) and
# iFind's own ``.TI`` sector indices; ``changeRatio`` likewise returns the daily percent
# move.  Unlisted names (open/high/low/close/volume/amount) are accepted verbatim, so they
# map to themselves, and any name iFind does not recognise is dropped from the response
# rather than erroring the request.  The response normaliser then folds the vendor headers
# back to canonical names through ``_COLUMN_ALIASES``.
_IFIND_REQUEST_INDICATORS: dict[str, str] = {
    "pre_close": "preClose",
    "pct_change": "changeRatio",
}


@dataclass(frozen=True)
class _IndexDateSeriesSpec:
    """Canonical report code mapped to one or more iFind THS_DS identifiers.

    The first identifier is the current preferred SuperCommand spelling.  Later
    values are backward-compatible aliases tried only if the preferred request
    returns no usable complete OHLC.
    """

    vendor_codes: tuple[str, ...]
    name: str
    wencai_query_name: str | None = None


# Report-facing codes remain stable while each iFind identifier is used exactly
# as supplied by SuperCommand / direct SDK verification.  In particular, the
# ``.GI``/``.HK`` suffixes matter: bare aliases can return success with an
# all-null OHLC frame.  All-null values are treated as unavailable rather than
# as a valid market observation.
_INDEX_DATE_SERIES_SPECS: dict[str, _IndexDateSeriesSpec] = {
    "SPX.GI": _IndexDateSeriesSpec(
        ("SPX.GI", "SPX"), "\u6807\u666e500", "\u6807\u666e500"
    ),
    "DJI.GI": _IndexDateSeriesSpec(
        ("DJI.GI", "DJI"), "\u9053\u743c\u65af\u5de5\u4e1a\u5e73\u5747", "\u9053\u743c\u65af\u5de5\u4e1a\u5e73\u5747"
    ),
    "NDX.GI": _IndexDateSeriesSpec(("NDX.GI", "NDX"), "\u7eb3\u65af\u8fbe\u514b100"),
    "SOX.GI": _IndexDateSeriesSpec(("SOX.GI", "SOX"), "\u8d39\u57ce\u534a\u5bfc\u4f53\u6307\u6570"),
    "HSTECH.HI": _IndexDateSeriesSpec(
        ("HSTECH.HK", "HSTECH.HI", "HISTECH", "HSTECH"),
        "\u6052\u751f\u79d1\u6280\u6307\u6570",
    ),
}

# Exact indicators verified against 000001.SH. iFind calls the low field
# ``ths_low_index`` rather than ``ths_low_price_index``.
_INDEX_DATE_SERIES_FIELDS: tuple[tuple[str, str], ...] = (
    ("pre_close", "ths_pre_close_index"),
    ("open", "ths_open_price_index"),
    ("high", "ths_high_price_index"),
    ("low", "ths_low_index"),
    ("close", "ths_close_price_index"),
)

_WENCAI_OHLC_LABELS: dict[str, str] = {
    "pre_close": "\u524d\u6536\u76d8\u4ef7",
    "open": "\u5f00\u76d8\u4ef7",
    "high": "\u6700\u9ad8\u4ef7",
    "low": "\u6700\u4f4e\u4ef7",
    "close": "\u6536\u76d8\u4ef7",
    "pct_change": "\u6da8\u8dcc\u5e45",
}
_WENCAI_HISTORY_MAX_CALENDAR_DAYS = 45
_WENCAI_MAX_WORKERS = 4


def _to_ifind_indicators(indicators: list[str]) -> str:
    """Map canonical indicator names to the vendor spellings THS_HQ expects."""

    return ",".join(_IFIND_REQUEST_INDICATORS.get(name, name) for name in indicators)


def detect_ifind_capabilities(sdk_module: ModuleType | None = None) -> dict[str, bool]:
    """Return availability without importing individual symbols unconditionally."""
    module = sdk_module
    if module is None:
        try:
            module = importlib.import_module("iFinDPy")
        except ImportError:
            return {name: False for name in KNOWN_SDK_SYMBOLS}
    return {name: callable(getattr(module, name, None)) for name in KNOWN_SDK_SYMBOLS}


def _as_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if hasattr(value, "__dict__"):
        return {key: item for key, item in vars(value).items() if not key.startswith("_")}
    return {}


def _response_field(response: Any, name: str, default: Any = None) -> Any:
    if isinstance(response, Mapping):
        return response.get(name, default)
    return getattr(response, name, default)


def _error_code(response: Any) -> int | None:
    if isinstance(response, bool):
        return 0 if response else 1
    if isinstance(response, int):
        return response
    value = _response_field(response, "errorcode", None)
    if value is None:
        value = _response_field(response, "error_code", None)
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_error_message(response: Any) -> str:
    message = _response_field(response, "errmsg", "") or _response_field(response, "message", "")
    return str(redact_sensitive_data(message))[:500]


def _normalise_column_name(name: object) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(name).strip().lower()).strip("_")


def _payload_to_frame(payload: Any) -> pd.DataFrame:
    if isinstance(payload, pd.DataFrame):
        return payload.copy()
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise IFindDataNormalizationError("iFind response data is not valid JSON") from exc
    if isinstance(payload, list):
        return pd.DataFrame(payload)
    if isinstance(payload, Mapping):
        if "data" in payload and len(payload) <= 12:
            return _payload_to_frame(payload["data"])
        try:
            return pd.DataFrame(payload)
        except ValueError:
            return pd.DataFrame([payload])
    mapping = _as_mapping(payload)
    if mapping:
        return _payload_to_frame(mapping.get("data", mapping))
    raise IFindDataNormalizationError(
        f"unsupported iFind response data type: {type(payload).__name__}"
    )


def _parse_number(value: Any) -> float | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "")
    if text in {"", "--", "-", "None", "nan", "NaN"}:
        return None
    multiplier = 1.0
    if text.endswith("亿"):
        multiplier, text = 1e8, text[:-1]
    elif text.endswith("万"):
        multiplier, text = 1e4, text[:-1]
    if text.endswith("%"):
        text = text[:-1]
    try:
        return float(text) * multiplier
    except ValueError as exc:
        raise IFindDataNormalizationError(
            f"cannot parse numeric iFind value: {str(value)[:80]}"
        ) from exc


def _find_column(columns: list[object], aliases: tuple[str, ...]) -> object | None:
    normalised = {_normalise_column_name(column): column for column in columns}
    for alias in aliases:
        if alias in normalised:
            return normalised[alias]
    return None


def _normalise_calendar_dates(values: Any, *, source: str) -> list[date]:
    """Return a sorted, de-duplicated date list from an iFind calendar payload."""
    if isinstance(values, pd.Series):
        candidates = values.tolist()
    elif isinstance(values, (list, tuple, set)):
        candidates = list(values)
    elif values is None:
        candidates = []
    else:
        raise IFindDataNormalizationError(
            f"{source} calendar payload must contain a sequence of dates"
        )

    if not candidates:
        raise IFindEmptyDataError(f"{source} calendar request returned no dates")

    parsed_dates: list[date] = []
    for value in candidates:
        if isinstance(value, datetime):
            parsed_dates.append(value.date())
            continue
        if isinstance(value, date):
            parsed_dates.append(value)
            continue

        value_text = str(value).strip()
        try:
            if re.fullmatch(r"\d{8}", value_text):
                parsed_dates.append(datetime.strptime(value_text, "%Y%m%d").date())
                continue
            parsed = pd.to_datetime(value_text, errors="coerce")
        except (TypeError, ValueError, OverflowError) as exc:
            raise IFindDataNormalizationError(
                f"{source} calendar contains an invalid date value"
            ) from exc
        if pd.isna(parsed):
            raise IFindDataNormalizationError(f"{source} calendar contains an invalid date value")
        parsed_dates.append(cast(pd.Timestamp, parsed).date())

    return sorted(set(parsed_dates))


def _calendar_dates_from_response(response: Any) -> list[date]:
    """Extract the documented ``tables.time`` sequence from THS_DateQuery."""
    tables = _response_field(response, "tables", None)
    if tables is None:
        raise IFindDataNormalizationError("iFind calendar response lacks tables.time")
    table_mapping = _as_mapping(tables)
    if "time" not in table_mapping:
        raise IFindDataNormalizationError("iFind calendar response lacks tables.time")
    return _normalise_calendar_dates(table_mapping["time"], source="iFind")


def normalize_ifind_response(
    response: Any, *, expected_codes: list[str] | None = None, source: str = "ifind"
) -> pd.DataFrame:
    """Normalise common SDK response containers to a validated, auditable dataframe.

    Unknown fields are retained in ``DataFrame.attrs`` as a mapping report rather
    than being silently treated as recognised market indicators.
    """
    error_code = _error_code(response)
    if error_code not in (None, 0):
        raise IFindRequestError(
            f"iFind returned errorcode={error_code}: {_safe_error_message(response)}"
        )
    response_map = _as_mapping(response)
    payload = _response_field(response, "data", response)
    frame = _payload_to_frame(payload)
    if frame.empty:
        raise IFindEmptyDataError("iFind returned no data")
    original_columns = list(frame.columns)
    mapping: dict[str, str] = {}
    normalised = pd.DataFrame(index=frame.index)
    for target, aliases in _COLUMN_ALIASES.items():
        source_column = _find_column(original_columns, aliases)
        if source_column is not None:
            normalised[target] = frame[source_column]
            mapping[target] = str(source_column)
    response_code = _response_field(response, "thscode", None)
    response_date = _response_field(response, "time", None)
    if "code" not in normalised and response_code:
        normalised["code"] = response_code
        mapping["code"] = "response.thscode"
    if "date" not in normalised and response_date:
        normalised["date"] = response_date
        mapping["date"] = "response.time"
    if "code" not in normalised and expected_codes and len(expected_codes) == 1:
        normalised["code"] = expected_codes[0]
        mapping["code"] = "expected_codes[0]"
    required = {"date", "code", "open", "high", "low", "close"}
    missing = sorted(required - set(normalised.columns))
    if missing:
        raise IFindDataNormalizationError(
            f"iFind response lacks required normalized fields: {', '.join(missing)}"
        )
    normalised["date"] = pd.to_datetime(normalised["date"], errors="coerce").dt.date
    if (
        normalised["date"].isna().any()
        or normalised["code"].isna().any()
        or (normalised["code"].astype(str).str.strip() == "").any()
    ):
        raise IFindDataNormalizationError(
            "iFind response contains empty or invalid date/code values"
        )
    for field in (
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
    ):
        normalised[field] = normalised[field].map(_parse_number) if field in normalised else None
    if normalised["pre_close"].notna().any():
        calculated = (normalised["close"] / normalised["pre_close"] - 1) * 100
        normalised["pct_change"] = normalised["pct_change"].where(
            normalised["pct_change"].notna(), calculated
        )
        normalised["amplitude"] = normalised["amplitude"].where(
            normalised["amplitude"].notna(),
            (normalised["high"] - normalised["low"]) / normalised["pre_close"] * 100,
        )
    if "name" not in normalised:
        normalised["name"] = None
    normalised["source"] = source
    normalised["retrieved_at"] = datetime.now(UTC)
    normalised["raw_indicator_name"] = json.dumps(mapping, ensure_ascii=False, sort_keys=True)
    duplicates = normalised.duplicated(["date", "code"], keep=False)
    if duplicates.any():
        raise IFindDataNormalizationError("iFind response contains duplicate date/code records")
    issues: list[dict[str, Any]] = []
    invalid_ohlc = (normalised["high"] < normalised[["open", "close", "low"]].max(axis=1)) | (
        normalised["low"] > normalised[["open", "close", "high"]].min(axis=1)
    )
    for _, row in normalised.loc[invalid_ohlc].iterrows():
        issues.append(
            DataQualityIssue(
                issue_type="invalid_ohlc",
                severity="error",
                message="OHLC relationship is invalid",
                code=str(row["code"]),
                trade_date=row["date"],
                source=source,
            ).model_dump(mode="json")
        )
    normalised.attrs["field_mapping"] = mapping
    normalised.attrs["unmapped_columns"] = [
        str(item) for item in original_columns if item not in mapping.values()
    ]
    normalised.attrs["response_metadata"] = {
        key: response_map.get(key)
        for key in ("indicators", "datatype", "perf", "dataVol", "time", "thscode")
        if key in response_map
    }
    normalised.attrs["data_quality_issues"] = issues
    return normalised[NORMALIZED_COLUMNS].sort_values(["date", "code"]).reset_index(drop=True)


class IFindClient:
    """An SDK boundary that is strict about availability, errors, and unverified capabilities."""

    is_mock = False

    def __init__(
        self,
        settings: Settings,
        *,
        sdk_module: ModuleType | None = None,
        date_series_adapter: Callable[..., Any] | None = None,
        sector_universe_loader: Callable[[], pd.DataFrame] | None = None,
        sector_constituents_loader: Callable[[str, date], pd.DataFrame] | None = None,
        calendar_loader: Callable[[date, date, str], list[date]] | None = None,
        health_check_request: Callable[[], Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self._sdk = sdk_module
        self._date_series_adapter = date_series_adapter
        self._sector_universe_loader = sector_universe_loader
        self._sector_constituents_loader = sector_constituents_loader
        self._calendar_loader = calendar_loader
        self._health_check_request = health_check_request
        self._sleep = sleep
        self._logged_in = False

    def _sdk_or_raise(self) -> ModuleType:
        if self._sdk is None:
            try:
                self._sdk = importlib.import_module("iFinDPy")
            except ImportError as exc:
                raise IFindSdkUnavailableError(
                    "iFinDPy SDK is not installed in this runtime"
                ) from exc
        return self._sdk

    def sdk_module(self) -> ModuleType:
        """Public accessor so verified loaders can issue documented SDK calls."""

        return self._sdk_or_raise()

    def use_ifind_universe(self, *, queries: Any | None = None) -> IFindClient:
        """Install the verified 问财/数据池 sector loaders and return ``self``.

        This is how the collector opts in to real sector discovery: the fail-closed
        default in :meth:`get_sector_universe` stays intact until a loader is set here.
        """

        from .ifind_universe import (
            make_sector_constituents_loader,
            make_sector_universe_loader,
        )

        self._sector_universe_loader = make_sector_universe_loader(self, queries)
        self._sector_constituents_loader = make_sector_constituents_loader(self)
        return self

    def capabilities(self) -> dict[str, bool]:
        try:
            return detect_ifind_capabilities(self._sdk_or_raise())
        except IFindSdkUnavailableError:
            return {name: False for name in KNOWN_SDK_SYMBOLS}

    def _function(self, name: str) -> Callable[..., Any]:
        function = getattr(self._sdk_or_raise(), name, None)
        if not callable(function):
            raise IFindSdkUnavailableError(f"iFinDPy capability {name} is unavailable")
        return cast(Callable[..., Any], function)

    def _call(self, function: Callable[..., Any], *args: Any) -> Any:
        executor = ThreadPoolExecutor(max_workers=1)
        future = executor.submit(function, *args)
        try:
            return future.result(timeout=self.settings.ifind_timeout_seconds)
        except FutureTimeoutError as exc:
            future.cancel()
            raise IFindRequestError("iFind request exceeded configured timeout") from exc
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    def _request(self, function: Callable[..., Any], *args: Any) -> Any:
        last_error: Exception | None = None
        for attempt in range(self.settings.ifind_max_retries + 1):
            started = time.perf_counter()
            try:
                response = self._call(function, *args)
                code = _error_code(response)
                if code not in (None, 0):
                    message = _safe_error_message(response)
                    if re.search(r"permission|authori[sz]|权限|无权限", message, re.I):
                        raise IFindPermissionError(f"iFind permission error (errorcode={code})")
                    raise IFindRequestError(f"iFind request failed (errorcode={code}): {message}")
                logger.info(
                    "ifind_request_completed",
                    extra={
                        "provider": "ifind",
                        "elapsed_ms": round((time.perf_counter() - started) * 1000),
                        "retry_count": attempt,
                        "status": "success",
                    },
                )
                return response
            except (IFindPermissionError, IFindRequestError) as exc:
                last_error = exc
                if (
                    isinstance(exc, IFindPermissionError)
                    or attempt >= self.settings.ifind_max_retries
                ):
                    raise
                self._sleep(2**attempt)
        raise IFindRequestError("iFind request failed") from last_error

    def login(self) -> None:
        if self._logged_in:
            health = self.health_check()
            if health.get("available"):
                return
            raise IFindDuplicateLoginError(
                "existing iFind session failed authenticated health check"
            )
        username = self.settings.ifind_username
        password = self.settings.ifind_password
        if username is None or password is None:
            raise IFindLoginError(
                "IFIND_USERNAME and IFIND_PASSWORD must be configured via environment"
            )
        response = self._call(
            self._function("THS_iFinDLogin"),
            username.get_secret_value(),
            password.get_secret_value(),
        )
        code = _error_code(response)
        if code not in (None, 0):
            message = _safe_error_message(response)
            if re.search(r"already|duplicate|重复", message, re.I):
                health = self.health_check()
                if health.get("available"):
                    self._logged_in = True
                    return
                raise IFindDuplicateLoginError(
                    "iFind reported duplicate login and health check failed"
                )
            raise IFindLoginError(f"iFind login failed (errorcode={code}): {message}")
        self._logged_in = True

    def logout(self) -> None:
        if not self._logged_in:
            return
        try:
            response = self._call(self._function("THS_iFinDLogout"))
            code = _error_code(response)
            if code not in (None, 0):
                logger.warning(
                    "ifind_logout_failed",
                    extra={"provider": "ifind", "status": "warning", "error_type": "logout_error"},
                )
        finally:
            self._logged_in = False

    def __enter__(self) -> IFindClient:
        self.login()
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.logout()

    def _chunks(self, codes: list[str]) -> list[list[str]]:
        if not codes:
            raise IFindRequestError("at least one iFind code is required")
        return [
            codes[index : index + self.settings.ifind_batch_size]
            for index in range(0, len(codes), self.settings.ifind_batch_size)
        ]

    def _get_hq_history_quotes(
        self,
        codes: list[str],
        start_date: date,
        end_date: date,
        indicators: list[str],
        interval: str,
    ) -> pd.DataFrame:
        hq = self._function("THS_HQ")
        parameter = f"Interval:{interval},CPS:1,fill:Omit"
        frames: list[pd.DataFrame] = []
        for chunk in self._chunks(codes):
            response = self._request(
                hq,
                self.settings.ifind_code_separator.join(chunk),
                _to_ifind_indicators(indicators),
                parameter,
                start_date.strftime("%Y-%m-%d"),
                end_date.strftime("%Y-%m-%d"),
            )
            frames.append(normalize_ifind_response(response, expected_codes=chunk))
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    def _wencai_ohlc_query(self, query_name: str, target_date: date) -> str:
        return (
            f"{query_name} {target_date.year}\u5e74{target_date.month}\u6708"
            f"{target_date.day}\u65e5 "
            "\u524d\u6536\u76d8\u4ef7 \u5f00\u76d8\u4ef7 \u6700\u9ad8\u4ef7 "
            "\u6700\u4f4e\u4ef7 \u6536\u76d8\u4ef7 \u6da8\u8dcc\u5e45"
        )

    def _wencai_column(
        self, columns: list[object], field: str, target_date: date
    ) -> object | None:
        label = _WENCAI_OHLC_LABELS[field]
        marker = f"[{target_date:%Y%m%d}]"
        for column in columns:
            text = str(column)
            if marker not in text or label not in text:
                continue
            if field == "close" and _WENCAI_OHLC_LABELS["pre_close"] in text:
                continue
            return column
        return None

    def _wencai_ohlc_row(
        self,
        response: Any,
        *,
        canonical_code: str,
        spec: _IndexDateSeriesSpec,
        target_date: date,
    ) -> dict[str, Any]:
        frame = _payload_to_frame(_response_field(response, "data", None))
        if frame.empty:
            raise IFindEmptyDataError(
                f"THS_WCQuery returned no rows for {canonical_code} on {target_date}"
            )
        raw_row = frame.iloc[0]
        columns = list(frame.columns)
        row: dict[str, Any] = {
            "date": target_date,
            "code": canonical_code,
            "name": spec.name,
        }
        missing: list[str] = []
        for field in ("pre_close", "open", "high", "low", "close", "pct_change"):
            column = self._wencai_column(columns, field, target_date)
            if column is None:
                if field in {"pre_close", "pct_change"}:
                    row[field] = None
                    continue
                missing.append(field)
                continue
            row[field] = _parse_number(raw_row.get(column))
        if missing:
            raise IFindDataNormalizationError(
                "THS_WCQuery response lacks required OHLC fields for "
                f"{canonical_code} on {target_date}: {', '.join(missing)}"
            )
        return row

    def _wencai_query_dates(self, start_date: date, end_date: date) -> list[date]:
        capped_start = max(
            start_date, end_date - timedelta(days=_WENCAI_HISTORY_MAX_CALENDAR_DAYS)
        )
        dates = [
            cast(pd.Timestamp, stamp).date()
            for stamp in pd.bdate_range(start=capped_start, end=end_date)
        ]
        if not dates and capped_start <= end_date:
            dates = [end_date]
        return dates

    def _get_one_index_date_series_from_wencai(
        self,
        canonical_code: str,
        spec: _IndexDateSeriesSpec,
        start_date: date,
        end_date: date,
    ) -> pd.DataFrame:
        if spec.wencai_query_name is None:
            raise IFindEmptyDataError(f"THS_WCQuery fallback is not configured for {canonical_code}")

        query_dates = self._wencai_query_dates(start_date, end_date)
        if not query_dates:
            raise IFindEmptyDataError(f"THS_WCQuery found no candidate dates for {canonical_code}")

        wc_query = self._function("THS_WCQuery")
        rows: list[dict[str, Any]] = []
        failures: list[str] = []

        def fetch(target_date: date) -> dict[str, Any]:
            response = self._request(
                wc_query,
                self._wencai_ohlc_query(spec.wencai_query_name or spec.name, target_date),
                "index",
                "format:dataframe",
            )
            return self._wencai_ohlc_row(
                response,
                canonical_code=canonical_code,
                spec=spec,
                target_date=target_date,
            )

        workers = min(_WENCAI_MAX_WORKERS, len(query_dates))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {executor.submit(fetch, item): item for item in query_dates}
            for future in as_completed(futures):
                target_date = futures[future]
                try:
                    rows.append(future.result())
                except Exception as exc:  # noqa: BLE001 - one holiday must not fail the window
                    failures.append(f"{target_date}: {redact_sensitive_data(str(exc))[:160]}")

        if not rows:
            details = "; ".join(failures[:5])
            raise IFindEmptyDataError(
                f"THS_WCQuery returned no usable OHLC for {canonical_code}"
                + (f" ({details})" if details else "")
            )

        frame = pd.DataFrame(rows)
        normalised = normalize_ifind_response(
            {"errorcode": 0, "data": frame},
            expected_codes=[canonical_code],
            source="ifind_ths_wcquery",
        )
        normalised["name"] = spec.name
        normalised.attrs["adapter"] = "THS_WCQuery"
        normalised.attrs["vendor_code"] = spec.vendor_codes[0]
        if failures:
            normalised.attrs["wencai_failures"] = failures[:10]
        return normalised

    def _get_one_index_date_series(
        self,
        canonical_code: str,
        start_date: date,
        end_date: date,
    ) -> pd.DataFrame:
        spec = _INDEX_DATE_SERIES_SPECS.get(
            canonical_code, _IndexDateSeriesSpec((canonical_code,), canonical_code)
        )
        vendor_indicators = [vendor for _, vendor in _INDEX_DATE_SERIES_FIELDS]
        failures: list[str] = []
        for vendor_code in spec.vendor_codes:
            try:
                response = self._request(
                    self._function("THS_DS"),
                    vendor_code,
                    ";".join(vendor_indicators),
                    ";" * (len(vendor_indicators) - 1),
                    "Days:Tradedays,Fill:Previous,Interval:D,block:history",
                    start_date.strftime("%Y-%m-%d"),
                    end_date.strftime("%Y-%m-%d"),
                )
                payload = _response_field(response, "data", None)
                frame = _payload_to_frame(payload)
                if frame.empty:
                    raise IFindEmptyDataError(
                        f"THS_DS returned no rows for {canonical_code} (vendor code {vendor_code})"
                    )
                rename = {vendor: canonical for canonical, vendor in _INDEX_DATE_SERIES_FIELDS}
                frame = frame.rename(columns={"time": "date", "thscode": "code", **rename})
                frame["code"] = canonical_code
                for field in ("open", "high", "low", "close", "pre_close"):
                    if field not in frame:
                        frame[field] = None
                    frame[field] = pd.to_numeric(frame[field], errors="coerce")
                frame = frame.dropna(subset=["open", "high", "low", "close"], how="any")
                if frame.empty:
                    raise IFindEmptyDataError(
                        "THS_DS accepted the request but returned no usable OHLC values for "
                        f"{canonical_code} (vendor code {vendor_code}); check indicator entitlement"
                    )
                normalised = normalize_ifind_response(
                    {"errorcode": 0, "data": frame},
                    expected_codes=[canonical_code],
                    source="ifind_ths_ds",
                )
                normalised["name"] = spec.name
                normalised.attrs["adapter"] = "THS_DS"
                normalised.attrs["vendor_code"] = vendor_code
                return normalised
            except ProviderError as exc:
                failures.append(f"{vendor_code}: {redact_sensitive_data(str(exc))[:180]}")
        attempted = ", ".join(spec.vendor_codes)
        details = "; ".join(failures)
        if spec.wencai_query_name is not None:
            try:
                return self._get_one_index_date_series_from_wencai(
                    canonical_code, spec, start_date, end_date
                )
            except ProviderError as exc:
                failures.append(f"THS_WCQuery: {redact_sensitive_data(str(exc))[:180]}")
                details = "; ".join(failures)
        raise IFindEmptyDataError(
            f"THS_DS returned no usable OHLC for {canonical_code}; attempted vendor codes "
            f"{attempted}" + (f" ({details})" if details else "")
        )

    def get_index_date_series_quotes(
        self, codes: list[str], start_date: date, end_date: date
    ) -> pd.DataFrame:
        """Fetch index OHLC with the verified THS_DS signature, one code at a time."""

        if start_date > end_date:
            raise IFindRequestError("start_date must not be after end_date")
        if not codes:
            raise IFindRequestError("at least one iFind code is required")
        frames: list[pd.DataFrame] = []
        failures: dict[str, str] = {}
        for code in codes:
            try:
                frames.append(self._get_one_index_date_series(code, start_date, end_date))
            except ProviderError as exc:
                failures[code] = str(redact_sensitive_data(str(exc)))[:300]
        if not frames:
            summary = "; ".join(f"{code}: {reason}" for code, reason in failures.items())
            raise IFindEmptyDataError(summary or "THS_DS index request returned no usable rows")
        result = pd.concat(frames, ignore_index=True)
        result.attrs["request_failures"] = failures
        adapters = sorted(
            {str(frame.attrs.get("adapter")) for frame in frames if frame.attrs.get("adapter")}
        )
        result.attrs["adapter"] = adapters[0] if len(adapters) == 1 else "mixed"
        if adapters:
            result.attrs["adapters"] = adapters
        return result

    def get_history_quotes(
        self,
        codes: list[str],
        start_date: date,
        end_date: date,
        indicators: list[str],
        interval: str = "D",
        adjustment: str = "none",
    ) -> pd.DataFrame:
        if adjustment != "none":
            raise IFindRequestError(
                "iFind adjustment parameter mapping is pending real-environment verification"
            )
        if start_date > end_date:
            raise IFindRequestError("start_date must not be after end_date")
        if not indicators:
            raise IFindRequestError("at least one iFind indicator is required")
        if not codes:
            raise IFindRequestError("at least one iFind code is required")

        hq_codes = [code for code in codes if code not in _INDEX_DATE_SERIES_SPECS]
        ds_codes = [code for code in codes if code in _INDEX_DATE_SERIES_SPECS]
        frames: list[pd.DataFrame] = []
        failures: dict[str, str] = {}
        if hq_codes:
            frames.append(
                self._get_hq_history_quotes(hq_codes, start_date, end_date, indicators, interval)
            )
        for code in ds_codes:
            try:
                frames.append(self._get_one_index_date_series(code, start_date, end_date))
            except ProviderError as exc:
                failures[code] = str(redact_sensitive_data(str(exc)))[:300]
        non_empty = [frame for frame in frames if not frame.empty]
        if not non_empty:
            summary = "; ".join(f"{code}: {reason}" for code, reason in failures.items())
            raise IFindEmptyDataError(
                summary or "iFind historical quote request returned no usable rows"
            )
        result = pd.concat(non_empty, ignore_index=True)
        result.attrs["request_failures"] = failures
        return result

    def get_realtime_quotes(self, codes: list[str], indicators: list[str]) -> pd.DataFrame:
        if not indicators:
            raise IFindRequestError("at least one iFind indicator is required")
        rq = self._function("THS_RQ")
        frames = [
            normalize_ifind_response(
                self._request(
                    rq,
                    self.settings.ifind_code_separator.join(chunk),
                    _to_ifind_indicators(indicators),
                    "",
                ),
                expected_codes=chunk,
            )
            for chunk in self._chunks(codes)
        ]
        result = (
            pd.concat(frames, ignore_index=True)
            if frames
            else pd.DataFrame(columns=NORMALIZED_COLUMNS)
        )
        if result.empty:
            raise IFindEmptyDataError("iFind realtime quote request returned no rows")
        return result

    def get_date_series(
        self, codes: list[str], indicators: list[str], start_date: date, end_date: date
    ) -> pd.DataFrame:
        if self._date_series_adapter is None:
            raise IFindRequestError("THS_DS invocation requires a verified injected adapter")
        return normalize_ifind_response(
            self._date_series_adapter(codes, indicators, start_date, end_date), expected_codes=codes
        )

    def get_sector_universe(self) -> pd.DataFrame:
        if self._sector_universe_loader is None:
            raise SectorUniverseError(
                "iFind sector-universe enumeration requires a verified injected loader "
                "or file import"
            )
        result = self._sector_universe_loader()
        if result.empty:
            raise SectorUniverseError("iFind sector-universe loader returned no sectors")
        return result.copy()

    def get_sector_constituents(self, sector_code: str, trade_date: date) -> pd.DataFrame:
        if self._sector_constituents_loader is None:
            raise SectorUniverseError(
                "iFind sector-constituent request requires a verified injected loader"
            )
        return self._sector_constituents_loader(sector_code, trade_date).copy()

    def get_trading_calendar(self, start_date: date, end_date: date, market: str) -> list[date]:
        if start_date > end_date:
            raise IFindRequestError("start_date must not be after end_date")
        if not market.strip():
            raise IFindRequestError("market must be a non-empty iFind exchange code")

        # A caller-supplied calendar remains the preferred source when one has
        # been explicitly verified for its market.  Otherwise, use the stable
        # SDK signature documented for THS_DateQuery.
        if self._calendar_loader is not None:
            return _normalise_calendar_dates(
                self._calendar_loader(start_date, end_date, market), source="injected"
            )

        exchange = {"CN": "SSE", "SH": "SSE", "SHSE": "SSE"}.get(
            market.strip().upper(), market.strip().upper()
        )
        response = self._request(
            self._function("THS_DateQuery"),
            exchange,
            "dateType:trade,period:D,dateFormat:0",
            start_date.strftime("%Y-%m-%d"),
            end_date.strftime("%Y-%m-%d"),
        )
        return _calendar_dates_from_response(response)

    def list_instruments(self) -> list[Any]:
        return []

    def health_check(self) -> dict[str, Any]:
        capabilities = self.capabilities()
        if not all(
            capabilities.get(name, False)
            for name in ("THS_iFinDLogin", "THS_iFinDLogout", "THS_HQ")
        ):
            return {
                "provider": "ifind",
                "available": False,
                "mock_mode": False,
                "capabilities": capabilities,
                "message": "required SDK capabilities unavailable",
            }
        if not self._logged_in:
            return {
                "provider": "ifind",
                "available": False,
                "mock_mode": False,
                "capabilities": capabilities,
                "message": "not logged in",
            }
        try:
            if self._health_check_request is not None:
                self._request(self._health_check_request)
            else:
                code = (self.settings.ifind_healthcheck_code or "").strip()
                if not code:
                    return {
                        "provider": "ifind",
                        "available": False,
                        "mock_mode": False,
                        "capabilities": capabilities,
                        "message": "IFIND_HEALTHCHECK_CODE is not configured",
                    }
                end_date = datetime.now(UTC).date()
                self.get_history_quotes(
                    [code],
                    end_date - timedelta(days=10),
                    end_date,
                    list(_HEALTHCHECK_INDICATORS),
                )
        except ProviderError as exc:
            return {
                "provider": "ifind",
                "available": False,
                "mock_mode": False,
                "capabilities": capabilities,
                "message": str(exc),
            }
        return {
            "provider": "ifind",
            "available": True,
            "mock_mode": False,
            "capabilities": capabilities,
            "message": "authenticated iFind health check succeeded",
        }
