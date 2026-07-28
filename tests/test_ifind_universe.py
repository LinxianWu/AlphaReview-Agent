"""Offline tests for the iFind sector-universe and constituents loaders."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest
from market_review.app.exceptions import SectorUniverseError
from market_review.app.providers.ifind_universe import (
    SectorQuery,
    enumerate_sector_universe,
    make_sector_constituents_loader,
    make_sector_universe_loader,
)


def _thsdata(frame: pd.DataFrame | None, errorcode: int = 0) -> dict[str, Any]:
    return {"errorcode": errorcode, "data": frame}


def _wc_module(mapping: dict[str, dict[str, Any]]) -> Any:
    def _ths_wc(query: str, domain: str) -> dict[str, Any]:
        assert domain == "zhishu"
        return mapping.get(query, _thsdata(None, errorcode=-1))

    return SimpleNamespace(THS_WC=_ths_wc)


def test_enumerate_tags_types_dedupes_and_reads_chinese_headers() -> None:
    industry = pd.DataFrame(
        {"指数代码": ["700750.TI", "700752.TI"], "指数简称": ["农林牧渔业指数", "制造业指数"]}
    )
    concept = pd.DataFrame(
        # 700752.TI is intentionally repeated to prove cross-query dedup keeps the first.
        {"指数代码": ["885001.TI", "700752.TI"], "指数简称": ["AI概念", "制造业指数"]}
    )
    module = _wc_module(
        {"同花顺一级行业指数": _thsdata(industry), "同花顺概念指数": _thsdata(concept)}
    )

    universe = enumerate_sector_universe(
        module,
        (
            SectorQuery("同花顺一级行业指数", "industry"),
            SectorQuery("同花顺概念指数", "concept"),
        ),
    )

    assert list(universe.columns) == ["code", "name", "sector_type"]
    assert universe["code"].tolist() == ["700750.TI", "700752.TI", "885001.TI"]
    assert universe.set_index("code").loc["700750.TI", "sector_type"] == "industry"
    assert universe.set_index("code").loc["885001.TI", "sector_type"] == "concept"


def test_failed_level_is_skipped_but_others_survive() -> None:
    good = pd.DataFrame({"指数代码": ["700750.TI"], "指数简称": ["农林牧渔业指数"]})
    module = _wc_module(
        {
            "同花顺一级行业指数": _thsdata(good),
            "同花顺概念指数": _thsdata(None, errorcode=-4210),
        }
    )

    universe = enumerate_sector_universe(
        module,
        (
            SectorQuery("同花顺一级行业指数", "industry"),
            SectorQuery("同花顺概念指数", "concept"),
        ),
    )

    assert universe["code"].tolist() == ["700750.TI"]


def test_all_levels_failing_raises() -> None:
    module = _wc_module({})
    with pytest.raises(SectorUniverseError):
        enumerate_sector_universe(module, (SectorQuery("x", "industry"),))


def test_code_column_detected_by_value_when_headers_unhelpful() -> None:
    frame = pd.DataFrame({"a": ["农林牧渔业指数", "制造业指数"], "b": ["700750.TI", "700752.TI"]})
    module = _wc_module({"q": _thsdata(frame)})

    universe = enumerate_sector_universe(module, (SectorQuery("q", "industry"),))

    assert universe["code"].tolist() == ["700750.TI", "700752.TI"]
    assert universe["name"].tolist() == ["农林牧渔业指数", "制造业指数"]


def test_universe_loader_closure_uses_client_sdk_module() -> None:
    frame = pd.DataFrame({"指数代码": ["700750.TI"], "指数简称": ["农林牧渔业指数"]})
    module = _wc_module({"同花顺一级行业指数": _thsdata(frame)})
    client = SimpleNamespace(sdk_module=lambda: module)

    loader = make_sector_universe_loader(
        client, (SectorQuery("同花顺一级行业指数", "industry"),)
    )
    universe = loader()

    assert universe["code"].tolist() == ["700750.TI"]


def test_constituents_loader_normalises_block_output() -> None:
    block = pd.DataFrame(
        {
            "DATE": ["2026-07-22", "2026-07-22"],
            "THSCODE": ["000001.SZ", "600000.SH"],
            "SECURITY_NAME": ["平安银行", "浦发银行"],
        }
    )
    module = SimpleNamespace(
        THS_DP=lambda pool, param, fields: _thsdata(block)
    )
    client = SimpleNamespace(sdk_module=lambda: module)

    loader = make_sector_constituents_loader(client)
    frame = loader("700780.TI", date(2026, 7, 22))

    assert list(frame.columns) == ["sector_code", "trade_date", "code", "name"]
    assert frame["code"].tolist() == ["000001.SZ", "600000.SH"]
    assert frame["sector_code"].unique().tolist() == ["700780.TI"]


def test_constituents_loader_raises_on_error_code() -> None:
    module = SimpleNamespace(THS_DP=lambda pool, param, fields: _thsdata(None, errorcode=-4210))
    client = SimpleNamespace(sdk_module=lambda: module)
    loader = make_sector_constituents_loader(client)
    with pytest.raises(SectorUniverseError):
        loader("700780.TI", date(2026, 7, 22))
