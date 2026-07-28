"""Provider-boundary tests that use only local fakes; real iFind stays opt-in."""

from __future__ import annotations

import os
import re
from datetime import date, timedelta
from types import ModuleType

import pandas as pd
import pytest
from market_review.app.config import Settings
from market_review.app.exceptions import (
    IFindDataNormalizationError,
    IFindEmptyDataError,
    IFindLoginError,
    IFindRequestError,
    IFindSdkUnavailableError,
)
from market_review.app.providers import ifind_sdk
from market_review.app.providers.ifind_sdk import (
    KNOWN_SDK_SYMBOLS,
    IFindClient,
    detect_ifind_capabilities,
    normalize_ifind_response,
)
from market_review.app.providers.mock import NORMALIZED_COLUMNS, MockProvider
from market_review.app.services.ranking import RankingService


def test_mock_provider_has_required_universe_dimensions_and_deterministic_market_values() -> None:
    as_of = date(2024, 12, 31)
    first = MockProvider(seed=1234, as_of_date=as_of, history_days=320)
    second = MockProvider(seed=1234, as_of_date=as_of, history_days=320)

    instruments = first.list_instruments()
    assert sum(item.asset_class == "a_share_core" for item in instruments) == 5
    assert sum(item.asset_class == "overseas" for item in instruments) == 5
    assert sum(item.asset_class == "macro_asset" for item in instruments) == 2

    sectors = first.get_sector_universe()
    assert (sectors["sector_type"] == "industry").sum() >= 50
    assert (sectors["sector_type"] == "concept").sum() >= 100

    start = as_of - timedelta(days=500)
    left = first.get_history_quotes(
        ["IND.001", "CON.001"], start, as_of, ["open", "high", "low", "close", "volume", "amount"]
    )
    right = second.get_history_quotes(
        ["IND.001", "CON.001"], start, as_of, ["open", "high", "low", "close", "volume", "amount"]
    )
    assert set(NORMALIZED_COLUMNS) <= set(left.columns)
    assert left.groupby("code").size().min() >= 300
    pd.testing.assert_frame_equal(
        left.drop(columns=["retrieved_at"]).reset_index(drop=True),
        right.drop(columns=["retrieved_at"]).reset_index(drop=True),
        check_dtype=False,
    )
    assert (left["high"] >= left[["open", "close", "low"]].max(axis=1)).all()
    assert (left["low"] <= left[["open", "close", "high"]].min(axis=1)).all()
    assert (left["volume"] >= 0).all()


def test_mock_provider_pins_stable_top_and_bottom_three_sectors() -> None:
    provider = MockProvider(seed=20260722, as_of_date=date(2024, 12, 31), history_days=320)
    universe = provider.get_sector_universe()
    codes = universe.loc[universe["code"].str.match(r"^(IND|CON)\.\d{3}$"), "code"].tolist()
    calendar = provider.get_trading_calendar(date(2020, 1, 1), date(2024, 12, 31), "CN")
    latest = calendar[-1]
    cross_section = provider.get_history_quotes(
        codes, latest, latest, ["open", "high", "low", "close", "pre_close", "amount"]
    )
    cross_section = cross_section.merge(
        universe[["code", "sector_type"]], on="code", how="left"
    ).rename(columns={"sector_type": "category"})

    ranking = RankingService().rank(cross_section, review_date=latest, top_n=3)

    assert [row.code for row in ranking.top_gainers] == ["CON.001", "IND.001", "CON.002"]
    assert [row.code for row in ranking.top_losers] == ["CON.100", "IND.050", "CON.099"]


def test_mock_provider_surfaces_configured_quality_and_history_scenarios() -> None:
    as_of = date(2024, 12, 31)
    quality = MockProvider(as_of_date=as_of, history_days=320, scenario="quality_issues")
    stale = MockProvider(as_of_date=as_of, history_days=320, scenario="stale_quotes")
    history = MockProvider(as_of_date=as_of, history_days=320, scenario="insufficient_history")
    calendar = quality.get_trading_calendar(date(2020, 1, 1), as_of, "CN")
    latest = calendar[-1]

    corrupted = quality.get_history_quotes(["IND.001"], latest, latest, ["open"])
    stale_frame = stale.get_history_quotes(["IND.001"], latest, latest, ["open"])
    assert (corrupted["high"] < corrupted["low"]).any()
    assert stale_frame["date"].iloc[-1] < latest
    assert history.get_data_quality_issues()[0].issue_type == "insufficient_history"


def test_mock_provider_context_manager_has_no_external_credentials_dependency() -> None:
    provider = MockProvider(as_of_date=date(2024, 12, 31), history_days=320)
    assert provider.health_check()["logged_in"] is False
    with provider as active:
        assert active.health_check()["available"] is True
        assert active.health_check()["logged_in"] is True
    assert provider.health_check()["logged_in"] is False


def test_mock_provider_rejects_too_short_history() -> None:
    with pytest.raises(ValueError, match="at least 300"):
        MockProvider(history_days=299)


def test_ifind_unavailable_sdk_is_reported_without_a_fallback_to_mock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(_: str) -> ModuleType:
        raise ImportError("SDK absent for test")

    monkeypatch.setattr(ifind_sdk.importlib, "import_module", unavailable)
    capabilities = detect_ifind_capabilities()
    assert capabilities == {name: False for name in KNOWN_SDK_SYMBOLS}

    client = IFindClient(Settings(mock_mode=False), sdk_module=None)
    with pytest.raises(IFindSdkUnavailableError, match="not installed"):
        client.get_history_quotes(["000001.SH"], date(2024, 1, 1), date(2024, 1, 2), ["close"])
    health = client.health_check()
    assert health["available"] is False
    assert health["mock_mode"] is False


def test_ifind_login_requires_environment_credentials_before_sdk_call() -> None:
    sdk = ModuleType("fake_ifind")
    calls: list[tuple[object, ...]] = []

    def login(*args: object) -> int:
        calls.append(args)
        return 0

    sdk.THS_iFinDLogin = login  # type: ignore[attr-defined]
    client = IFindClient(Settings(ifind_username=None, ifind_password=None), sdk_module=sdk)

    with pytest.raises(IFindLoginError, match="IFIND_USERNAME"):
        client.login()
    assert calls == []


def test_ifind_normalization_preserves_valid_rows_and_redacts_error_details() -> None:
    response = {
        "errorcode": 0,
        "data": [
            {
                "date": "2024-01-02",
                "thscode": "000001.SH",
                "open": "10",
                "high": "12",
                "low": "9",
                "close": "11",
                "pre_close": "10",
                "volume": "100",
                "amount": "200",
            }
        ],
    }
    normalized = normalize_ifind_response(response)
    assert list(normalized.columns) == NORMALIZED_COLUMNS
    assert normalized.loc[0, "date"] == date(2024, 1, 2)
    assert normalized.loc[0, "code"] == "000001.SH"
    assert normalized.loc[0, "pct_change"] == pytest.approx(10.0)
    assert normalized.loc[0, "amplitude"] == pytest.approx(30.0)
    assert normalized.attrs["field_mapping"]["code"] == "thscode"

    with pytest.raises(IFindRequestError) as captured:
        normalize_ifind_response(
            {"errorcode": 7, "errmsg": "authorization=unit-ifind-error-token", "data": []}
        )
    assert "unit-ifind-error-token" not in str(captured.value)
    assert "[REDACTED]" in str(captured.value)


def test_ifind_history_requests_are_chunked_using_only_detected_sdk_capabilities() -> None:
    sdk = ModuleType("fake_ifind")
    calls: list[str] = []

    def hq(codes: str, _indicators: str, _params: str, start: str, _end: str) -> dict[str, object]:
        calls.append(codes)
        rows = [
            {
                "date": start,
                "thscode": code,
                "open": 10,
                "high": 11,
                "low": 9,
                "close": 10,
                "pre_close": 10,
            }
            for code in codes.split(",")
        ]
        return {"errorcode": 0, "data": rows}

    sdk.THS_HQ = hq  # type: ignore[attr-defined]
    settings = Settings(ifind_batch_size=2, ifind_max_retries=0)
    client = IFindClient(settings, sdk_module=sdk)
    rows = client.get_history_quotes(
        ["A", "B", "C"], date(2024, 1, 2), date(2024, 1, 2), ["open", "high", "low", "close"]
    )

    assert calls == ["A,B", "C"]
    assert rows["code"].tolist() == ["A", "B", "C"]


def test_ifind_health_check_uses_configured_code_with_ths_hq() -> None:
    sdk = ModuleType("fake_ifind")
    hq_calls: list[tuple[str, str, str, str, str]] = []

    def login(_username: str, _password: str) -> int:
        return 0

    def logout() -> int:
        return 0

    def hq(codes: str, indicators: str, params: str, start: str, end: str) -> dict[str, object]:
        hq_calls.append((codes, indicators, params, start, end))
        return {
            "errorcode": 0,
            "data": [
                {
                    "date": end,
                    "thscode": codes,
                    "open": 10,
                    "high": 11,
                    "low": 9,
                    "close": 10.5,
                    "pre_close": 10,
                    "volume": 100,
                    "amount": 1000,
                }
            ],
        }

    sdk.THS_iFinDLogin = login  # type: ignore[attr-defined]
    sdk.THS_iFinDLogout = logout  # type: ignore[attr-defined]
    sdk.THS_HQ = hq  # type: ignore[attr-defined]
    settings = Settings(
        ifind_username="unit-user",
        ifind_password="unit-password",
        ifind_healthcheck_code="000001.SH",
        ifind_max_retries=0,
    )
    client = IFindClient(settings, sdk_module=sdk)

    client.login()
    health = client.health_check()

    assert health["available"] is True
    assert hq_calls[0][0] == "000001.SH"
    # ``pre_close`` is sent to THS_HQ under iFind's own ``preClose`` spelling; the snake_case
    # request name returns a null column against the live API (verified 2026-07-22).
    assert hq_calls[0][1].split(",") == [
        "open",
        "high",
        "low",
        "close",
        "preClose",
        "volume",
        "amount",
    ]


def test_ifind_health_check_requires_configured_code_when_no_callback_is_injected() -> None:
    sdk = ModuleType("fake_ifind")

    def login(_username: str, _password: str) -> int:
        return 0

    def logout() -> int:
        return 0

    def hq(*_args: object) -> object:
        raise AssertionError("THS_HQ should not run without IFIND_HEALTHCHECK_CODE")

    sdk.THS_iFinDLogin = login  # type: ignore[attr-defined]
    sdk.THS_iFinDLogout = logout  # type: ignore[attr-defined]
    sdk.THS_HQ = hq  # type: ignore[attr-defined]
    client = IFindClient(
        Settings(
            ifind_username="unit-user",
            ifind_password="unit-password",
            ifind_healthcheck_code=None,
        ),
        sdk_module=sdk,
    )

    client.login()
    health = client.health_check()

    assert health["available"] is False
    assert health["message"] == "IFIND_HEALTHCHECK_CODE is not configured"


def test_ifind_health_check_preserves_an_injected_request() -> None:
    sdk = ModuleType("fake_ifind")
    callbacks: list[str] = []

    def login(_username: str, _password: str) -> int:
        return 0

    def logout() -> int:
        return 0

    def hq(*_args: object) -> object:
        raise AssertionError("THS_HQ should not run when a callback is injected")

    def health_request() -> int:
        callbacks.append("called")
        return 0

    sdk.THS_iFinDLogin = login  # type: ignore[attr-defined]
    sdk.THS_iFinDLogout = logout  # type: ignore[attr-defined]
    sdk.THS_HQ = hq  # type: ignore[attr-defined]
    client = IFindClient(
        Settings(
            ifind_username="unit-user",
            ifind_password="unit-password",
            ifind_healthcheck_code=None,
        ),
        sdk_module=sdk,
        health_check_request=health_request,
    )

    client.login()
    health = client.health_check()

    assert health["available"] is True
    assert callbacks == ["called"]


def test_ifind_calendar_uses_documented_date_query_and_normalizes_dates() -> None:
    sdk = ModuleType("fake_ifind")
    calls: list[tuple[str, str, str, str]] = []

    def date_query(exchange: str, params: str, start: str, end: str) -> dict[str, object]:
        calls.append((exchange, params, start, end))
        return {
            "errorcode": 0,
            "tables": {"time": ["20240105", "2024-01-08", "2024-01-08"]},
        }

    sdk.THS_DateQuery = date_query  # type: ignore[attr-defined]
    client = IFindClient(Settings(ifind_max_retries=0), sdk_module=sdk)

    calendar = client.get_trading_calendar(date(2024, 1, 5), date(2024, 1, 9), "CN")

    assert calendar == [date(2024, 1, 5), date(2024, 1, 8)]
    assert calls == [
        (
            "SSE",
            "dateType:trade,period:D,dateFormat:0",
            "2024-01-05",
            "2024-01-09",
        )
    ]


def test_ifind_calendar_prefers_an_injected_loader_and_rejects_bad_sdk_payloads() -> None:
    sdk = ModuleType("fake_ifind")

    def unexpected_sdk_call(*_args: object) -> object:
        raise AssertionError("calendar loader should take precedence over the SDK")

    sdk.THS_DateQuery = unexpected_sdk_call  # type: ignore[attr-defined]
    loader_calls: list[tuple[date, date, str]] = []

    def loader(start: date, end: date, market: str) -> list[date]:
        loader_calls.append((start, end, market))
        return [date(2024, 1, 8), date(2024, 1, 5), date(2024, 1, 8)]

    client = IFindClient(Settings(ifind_max_retries=0), sdk_module=sdk, calendar_loader=loader)
    assert client.get_trading_calendar(date(2024, 1, 5), date(2024, 1, 9), "CN") == [
        date(2024, 1, 5),
        date(2024, 1, 8),
    ]
    assert loader_calls == [(date(2024, 1, 5), date(2024, 1, 9), "CN")]

    def malformed_date_query(*_args: object) -> dict[str, object]:
        return {"errorcode": 0, "tables": {"time": ["not-a-date"]}}

    sdk.THS_DateQuery = malformed_date_query  # type: ignore[attr-defined]
    direct_client = IFindClient(Settings(ifind_max_retries=0), sdk_module=sdk)
    with pytest.raises(IFindDataNormalizationError, match="invalid date"):
        direct_client.get_trading_calendar(date(2024, 1, 5), date(2024, 1, 9), "CN")


def test_ifind_context_manager_always_attempts_logout_after_successful_login() -> None:
    sdk = ModuleType("fake_ifind")
    state = {"login": 0, "logout": 0}

    def login(_username: str, _password: str) -> int:
        state["login"] += 1
        return 0

    def logout() -> int:
        state["logout"] += 1
        return 0

    sdk.THS_iFinDLogin = login  # type: ignore[attr-defined]
    sdk.THS_iFinDLogout = logout  # type: ignore[attr-defined]
    settings = Settings(ifind_username="unit-user", ifind_password="unit-password")
    with IFindClient(settings, sdk_module=sdk):
        assert state["login"] == 1
    assert state == {"login": 1, "logout": 1}


@pytest.mark.integration
def test_real_ifind_health_check_requires_explicit_operator_enablement() -> None:
    """This is never run by default and never prints credentials or provider payloads."""
    if os.getenv("RUN_IFIND_INTEGRATION") != "1":
        pytest.skip("set RUN_IFIND_INTEGRATION=1 after SDK installation and credential setup")
    settings = Settings(mock_mode=False)
    if not settings.ifind_credentials_configured:
        pytest.skip("iFind credentials are not configured")
    client = IFindClient(settings)
    capabilities = client.capabilities()
    if not all(
        capabilities.get(name, False) for name in ("THS_iFinDLogin", "THS_iFinDLogout", "THS_HQ")
    ):
        pytest.skip("required installed iFind SDK capabilities are unavailable")
    client.login()
    try:
        health = client.health_check()
        assert health["provider"] == "ifind"
        assert health["mock_mode"] is False
    finally:
        client.logout()


def _index_ds_frame(*, valid: bool = True) -> pd.DataFrame:
    value = 10.0 if valid else None
    return pd.DataFrame(
        {
            "time": ["2024-01-02", "2024-01-03"],
            "thscode": ["vendor", "vendor"],
            "ths_pre_close_index": [value, value],
            "ths_open_price_index": [value, value],
            "ths_high_price_index": [11.0 if valid else None, 11.0 if valid else None],
            "ths_low_index": [9.0 if valid else None, 9.0 if valid else None],
            "ths_close_price_index": [10.5 if valid else None, 10.5 if valid else None],
        }
    )


def test_ifind_index_date_series_maps_supercommand_vendor_codes() -> None:
    sdk = ModuleType("fake_ifind")
    calls: list[tuple[str, str, str, str, str, str]] = []

    def ds(
        code: str,
        indicators: str,
        params: str,
        global_params: str,
        start: str,
        end: str,
    ) -> dict[str, object]:
        calls.append((code, indicators, params, global_params, start, end))
        return {"errorcode": 0, "data": _index_ds_frame()}

    sdk.THS_DS = ds  # type: ignore[attr-defined]
    client = IFindClient(Settings(ifind_max_retries=0), sdk_module=sdk)

    rows = client.get_index_date_series_quotes(
        ["SPX.GI", "HSTECH.HI"], date(2024, 1, 2), date(2024, 1, 3)
    )

    assert [call[0] for call in calls] == ["SPX.GI", "HSTECH.HK"]
    assert all(call[2] == ";;;;" for call in calls)
    assert all("ths_low_index" in call[1] for call in calls)
    assert set(rows["code"]) == {"SPX.GI", "HSTECH.HI"}
    assert set(rows["name"]) == {"\u6807\u666e500", "\u6052\u751f\u79d1\u6280\u6307\u6570"}
    assert rows[["open", "high", "low", "close"]].notna().all().all()


def test_ifind_index_date_series_preserves_verified_ndx_and_sox_suffixes() -> None:
    sdk = ModuleType("fake_ifind")
    calls: list[str] = []

    def ds(code: str, *_args: object) -> dict[str, object]:
        calls.append(code)
        return {"errorcode": 0, "data": _index_ds_frame()}

    sdk.THS_DS = ds  # type: ignore[attr-defined]
    client = IFindClient(Settings(ifind_max_retries=0), sdk_module=sdk)

    rows = client.get_index_date_series_quotes(
        ["NDX.GI", "SOX.GI"], date(2024, 1, 2), date(2024, 1, 3)
    )

    assert calls == ["NDX.GI", "SOX.GI"]
    assert set(rows["code"]) == {"NDX.GI", "SOX.GI"}
    assert rows[["open", "high", "low", "close"]].notna().all().all()


def test_ifind_index_date_series_retries_legacy_hstech_alias_only_after_hstech_hk_fails() -> None:
    sdk = ModuleType("fake_ifind")
    calls: list[str] = []

    def ds(code: str, *_args: object) -> dict[str, object]:
        calls.append(code)
        return {"errorcode": 0, "data": _index_ds_frame(valid=code == "HSTECH")}

    sdk.THS_DS = ds  # type: ignore[attr-defined]
    client = IFindClient(Settings(ifind_max_retries=0), sdk_module=sdk)

    rows = client.get_index_date_series_quotes(["HSTECH.HI"], date(2024, 1, 2), date(2024, 1, 3))

    assert calls == ["HSTECH.HK", "HSTECH.HI", "HISTECH", "HSTECH"]
    assert set(rows["code"]) == {"HSTECH.HI"}
    assert rows.attrs["vendor_code"] == "HSTECH"


def test_ifind_index_date_series_falls_back_to_wencai_for_sp500() -> None:
    sdk = ModuleType("fake_ifind")
    ds_calls: list[str] = []
    wc_queries: list[str] = []

    def ds(code: str, *_args: object) -> dict[str, object]:
        ds_calls.append(code)
        return {"errorcode": 0, "data": _index_ds_frame(valid=False)}

    def wc(query: str, domain: str, data_format: str) -> dict[str, object]:
        wc_queries.append(query)
        assert domain == "index"
        assert data_format == "format:dataframe"
        matched = re.search(r"(\d{4})\u5e74(\d{1,2})\u6708(\d{1,2})\u65e5", query)
        assert matched is not None
        year, month, day = (int(item) for item in matched.groups())
        date_text = date(year, month, day).strftime("%Y%m%d")
        return {
            "errorcode": 0,
            "data": pd.DataFrame(
                {
                    "\u6307\u6570\u4ee3\u7801": ["SPX.GI"],
                    "\u6307\u6570\u7b80\u79f0": ["\u6807\u666e500"],
                    f"\u7f8e\u80a1\u6307\u6570@\u524d\u6536\u76d8\u4ef7[{date_text}]": [99.0],
                    f"\u7f8e\u80a1\u6307\u6570@\u5f00\u76d8\u4ef7[{date_text}]": [100.0],
                    f"\u7f8e\u80a1\u6307\u6570@\u6700\u9ad8\u4ef7[{date_text}]": [102.0],
                    f"\u7f8e\u80a1\u6307\u6570@\u6700\u4f4e\u4ef7[{date_text}]": [98.0],
                    f"\u7f8e\u80a1\u6307\u6570@\u6536\u76d8\u4ef7[{date_text}]": [101.0],
                    f"\u7f8e\u80a1\u6307\u6570@\u6da8\u8dcc\u5e45[{date_text}]": [2.02],
                }
            ),
        }

    sdk.THS_DS = ds  # type: ignore[attr-defined]
    sdk.THS_WCQuery = wc  # type: ignore[attr-defined]
    client = IFindClient(Settings(ifind_max_retries=0), sdk_module=sdk)

    rows = client.get_index_date_series_quotes(
        ["SPX.GI"], date(2024, 1, 2), date(2024, 1, 3)
    )

    assert ds_calls == ["SPX.GI", "SPX"]
    assert len(wc_queries) == 2
    assert set(rows["date"]) == {date(2024, 1, 2), date(2024, 1, 3)}
    assert rows["code"].unique().tolist() == ["SPX.GI"]
    assert rows[["open", "high", "low", "close", "pre_close"]].notna().all().all()
    assert rows.attrs["adapter"] == "THS_WCQuery"
    assert set(rows["source"]) == {"ifind_ths_wcquery"}


def test_ifind_index_date_series_rejects_all_null_ohlc() -> None:
    sdk = ModuleType("fake_ifind")
    sdk.THS_DS = lambda *_args: {  # type: ignore[attr-defined]
        "errorcode": 0,
        "data": _index_ds_frame(valid=False),
    }
    client = IFindClient(Settings(ifind_max_retries=0), sdk_module=sdk)

    with pytest.raises(IFindEmptyDataError, match="no usable OHLC"):
        client.get_index_date_series_quotes(["SPX.GI"], date(2024, 1, 2), date(2024, 1, 3))


def test_ifind_index_date_series_keeps_success_when_another_code_is_empty() -> None:
    sdk = ModuleType("fake_ifind")

    def ds(code: str, *_args: object) -> dict[str, object]:
        return {"errorcode": 0, "data": _index_ds_frame(valid=code == "SPX.GI")}

    sdk.THS_DS = ds  # type: ignore[attr-defined]
    client = IFindClient(Settings(ifind_max_retries=0), sdk_module=sdk)

    rows = client.get_index_date_series_quotes(
        ["SPX.GI", "HSTECH.HI"], date(2024, 1, 2), date(2024, 1, 3)
    )

    assert set(rows["code"]) == {"SPX.GI"}
    assert "HSTECH.HI" in rows.attrs["request_failures"]
