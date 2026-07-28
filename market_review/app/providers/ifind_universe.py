"""Build the sector universe and block constituents from iFind's own indices.

Discovered live against the authorised account (2026-07-22): iFind rejects
Wind-style ``801010.SI`` codes.  Its own indices carry the ``.TI`` suffix and are
enumerated through 问财 (``THS_WC(query, "zhishu")``); block constituents come from
the data pool (``THS_DP("block", "YYYY-MM-DD;<blockID>", ...)``).

These builders return the injectable callables ``IFindClient`` already expects, so
the fail-closed contract in :mod:`ifind_sdk` stays intact — the client only gains a
real loader when one is deliberately installed.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any, Protocol

import pandas as pd

from ..exceptions import SectorUniverseError

logger = logging.getLogger("market_review.ifind.universe")

__all__ = [
    "DEFAULT_SECTOR_QUERIES",
    "SectorQuery",
    "enumerate_sector_universe",
    "make_sector_constituents_loader",
    "make_sector_universe_loader",
]

_CODE_RE = re.compile(r"^[0-9A-Za-z]+\.[A-Za-z]{1,3}$")
_WENCAI_INDEX_DOMAIN = "zhishu"


class _SdkHolder(Protocol):
    """The small slice of ``IFindClient`` these loaders rely on."""

    def sdk_module(self) -> Any: ...


@dataclass(frozen=True)
class SectorQuery:
    """A 问财 query plus the sector class every row it returns should carry."""

    query: str
    sector_type: str


# Verified live (2026-07-22) against the authorised account: the level-scoped 问财
# queries "同花顺一级/二级行业指数" return no rows for this entitlement, while the
# unscoped "同花顺行业指数" (all levels) and "同花顺概念指数" resolve cleanly.  We use the
# verified pair so industries are never silently dropped; dedup by code keeps the
# multi-level industry rows from double-counting.  Operators can widen this deliberately;
# the loader never silently truncates whatever it is handed.
DEFAULT_SECTOR_QUERIES: tuple[SectorQuery, ...] = (
    SectorQuery("同花顺行业指数", "industry"),
    SectorQuery("同花顺概念指数", "concept"),
)


def _errorcode(response: Any) -> int | None:
    value = response.get("errorcode") if isinstance(response, Mapping) else getattr(
        response, "errorcode", None
    )
    return int(value) if isinstance(value, int) else None


def _dataframe(response: Any) -> pd.DataFrame | None:
    data = response.get("data") if isinstance(response, Mapping) else getattr(response, "data", None)
    if isinstance(data, pd.DataFrame):
        return data
    if data is None:
        return None
    try:
        return pd.DataFrame(data)
    except (ValueError, TypeError):
        return None


def _pick_code_name_columns(frame: pd.DataFrame) -> tuple[Any, Any]:
    """Locate the index-code and index-name columns without hardcoding vendor headers."""

    code_column: Any = None
    name_column: Any = None
    for column in frame.columns:
        header = str(column)
        lowered = header.lower()
        if code_column is None and ("代码" in header or "code" in lowered or "thscode" in lowered):
            code_column = column
        if name_column is None and ("简称" in header or "名称" in header or "name" in lowered):
            name_column = column
    if code_column is None:
        for column in frame.columns:
            series = frame[column].astype(str).str.strip()
            if len(series) and series.map(lambda value: bool(_CODE_RE.match(value))).mean() > 0.6:
                code_column = column
                break
    if name_column is None:
        for column in frame.columns:
            if column != code_column:
                name_column = column
                break
    if code_column is None or name_column is None:
        raise SectorUniverseError("无法从问财返回中识别指数代码或名称列")
    return code_column, name_column


def enumerate_sector_universe(
    module: Any, queries: tuple[SectorQuery, ...] = DEFAULT_SECTOR_QUERIES
) -> pd.DataFrame:
    """Return a ``code, name, sector_type`` frame of iFind industry/concept indices."""

    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    dropped_queries: list[str] = []
    for spec in queries:
        response = module.THS_WC(spec.query, _WENCAI_INDEX_DOMAIN)
        error = _errorcode(response)
        frame = _dataframe(response)
        if error not in (0, None) or frame is None or frame.empty:
            # A single level failing must not abort the others; record it instead of
            # pretending the universe is smaller than it is.
            dropped_queries.append(spec.query)
            logger.warning(
                "ifind_sector_query_failed",
                extra={"query": spec.query, "errorcode": error},
            )
            continue
        code_column, name_column = _pick_code_name_columns(frame)
        for _, record in frame.iterrows():
            code = str(record[code_column]).strip()
            if not code or code in seen or not _CODE_RE.match(code):
                continue
            name = str(record[name_column]).strip()
            seen.add(code)
            rows.append({"code": code, "name": name or code, "sector_type": spec.sector_type})
    if dropped_queries:
        logger.info("ifind_sector_queries_dropped", extra={"queries": dropped_queries})
    universe = pd.DataFrame(rows, columns=["code", "name", "sector_type"])
    if universe.empty:
        raise SectorUniverseError(
            "iFind 未返回任何行业或概念指数；请检查账户问财权限或查询词"
        )
    return universe


def _normalise_constituents(
    frame: pd.DataFrame | None, *, sector_code: str, trade_date: date
) -> pd.DataFrame:
    columns = ["sector_code", "trade_date", "code", "name"]
    if frame is None or frame.empty:
        return pd.DataFrame(columns=columns)
    lowered = {str(column).lower(): column for column in frame.columns}
    code_column = next(
        (lowered[key] for key in ("thscode", "code", "证券代码") if key in lowered), None
    )
    name_column = next(
        (lowered[key] for key in ("security_name", "name", "证券名称") if key in lowered), None
    )
    # Fall back to positional detection for the vendor's upper-cased headers.
    if code_column is None:
        for column in frame.columns:
            series = frame[column].astype(str).str.strip()
            if len(series) and series.map(lambda value: bool(_CODE_RE.match(value))).mean() > 0.6:
                code_column = column
                break
    records: list[dict[str, Any]] = []
    for _, row in frame.iterrows():
        code = str(row[code_column]).strip() if code_column is not None else ""
        if not code:
            continue
        name = str(row[name_column]).strip() if name_column is not None else ""
        records.append(
            {"sector_code": sector_code, "trade_date": trade_date, "code": code, "name": name}
        )
    return pd.DataFrame(records, columns=columns)


def make_sector_universe_loader(
    client: _SdkHolder, queries: tuple[SectorQuery, ...] | None = None
) -> Callable[[], pd.DataFrame]:
    """Return a zero-argument loader suitable for ``IFindClient(sector_universe_loader=...)``."""

    selected = queries or DEFAULT_SECTOR_QUERIES

    def _loader() -> pd.DataFrame:
        return enumerate_sector_universe(client.sdk_module(), selected)

    return _loader


def make_sector_constituents_loader(
    client: _SdkHolder,
) -> Callable[[str, date], pd.DataFrame]:
    """Return a ``(sector_code, trade_date) -> DataFrame`` block-constituents loader."""

    def _loader(sector_code: str, trade_date: date) -> pd.DataFrame:
        module = client.sdk_module()
        response = module.THS_DP(
            "block",
            f"{trade_date.isoformat()};{sector_code}",
            "date:Y,thscode:Y,security_name:Y",
        )
        error = _errorcode(response)
        if error not in (0, None):
            raise SectorUniverseError(
                f"iFind 板块成分股查询失败 (errorcode={error}) code={sector_code}"
            )
        return _normalise_constituents(
            _dataframe(response), sector_code=sector_code, trade_date=trade_date
        )

    return _loader
