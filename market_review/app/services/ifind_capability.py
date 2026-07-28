"""Detect which iFind SDK functions and account entitlements are actually usable.

The service separates two questions the daily job must never conflate:

* ``available`` — is the ``THS_*`` function present and callable in the installed
  ``iFinDPy`` build?  This is decided by inspecting the real module, never by
  assuming a documented name exists.
* ``verified`` — did a minimal live call actually succeed for this account?  Only
  capabilities with a safe, side-effect-free probe are exercised.  Capabilities
  whose vendor signature would have to be guessed (indicator spellings for date
  series / basic data / reports / macro / news) are reported ``available`` but
  ``verified=false`` with an explicit reason rather than a hopeful ``true``.

The report is redacted and written to ``data/reference/ifind_capabilities.json``.
Credentials are only passed to ``THS_iFinDLogin`` and never logged or stored.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

from ..config import Settings
from ..logging_config import redact_sensitive_data

logger = logging.getLogger("market_review.ifind.capability")

__all__ = [
    "CapabilityResult",
    "CapabilitySpec",
    "IFindCapabilityReport",
    "IFindCapabilityService",
]

_UNVERIFIED_ACCOUNT = "当前账户无权限或接口尚未确认"
_UNVERIFIED_ENV = "需要在真实iFind环境验证"
_UNPROBED_SIGNATURE = "函数可用但未做最小实测，避免猜测指标名或参数"
_NEWS_UNVERIFIED = "iFind新闻/事件接口尚未在真实环境验证，不得声称可直接返回完整新闻"


def _errorcode(response: Any) -> int | None:
    if isinstance(response, Mapping):
        value = response.get("errorcode")
    else:
        value = getattr(response, "errorcode", None)
    return int(value) if isinstance(value, int) else None


def _payload(response: Any) -> Any:
    if isinstance(response, Mapping):
        return response.get("data", response.get("tables"))
    return getattr(response, "data", None)


def require_nonempty(response: Any) -> None:
    """Raise unless a THSData/dict response carries ``errorcode==0`` and rows."""

    code = _errorcode(response)
    if code not in (0, None):
        message = ""
        if not isinstance(response, Mapping):
            message = str(getattr(response, "errmsg", "") or "")
        raise RuntimeError(f"errorcode={code} {message}".strip())
    data = _payload(response)
    if data is None:
        raise RuntimeError("response contained no data")
    if hasattr(data, "empty"):
        if bool(data.empty):
            raise RuntimeError("response returned an empty table")
        return
    if not data:
        raise RuntimeError("response returned no rows")


@dataclass(frozen=True)
class ProbeContext:
    """Everything a live probe may touch, injected so tests avoid the network."""

    module: ModuleType
    settings: Settings
    as_of: date


# A probe performs one minimal, read-only call and raises on any failure.  ``None``
# means the capability is only surface-detected (available) and never claimed
# verified without a real call.
Probe = Callable[[ProbeContext], None]


@dataclass(frozen=True)
class CapabilitySpec:
    key: str
    description: str
    functions: tuple[str, ...]
    probe: Probe | None = None
    unverified_reason: str = _UNVERIFIED_ENV


@dataclass(frozen=True)
class CapabilityResult:
    key: str
    description: str
    available: bool
    verified: bool
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"available": self.available, "verified": self.verified}
        if self.reason:
            payload["reason"] = self.reason
        return payload


@dataclass(frozen=True)
class IFindCapabilityReport:
    checked_at: datetime
    sdk_available: bool
    login_success: bool
    capabilities: tuple[CapabilityResult, ...]
    login_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "checked_at": self.checked_at.isoformat(),
            "sdk_available": self.sdk_available,
            "login_success": self.login_success,
            "capabilities": {
                result.key: result.to_dict()
                for result in sorted(self.capabilities, key=lambda item: item.key)
            },
        }
        if self.login_reason:
            document["login_reason"] = self.login_reason
        return document


# --- Minimal probes -------------------------------------------------------------
#
# These reuse the already-verified ``IFindClient`` request path where one exists so
# a passing probe means the exact code the pipeline runs also works.


def _client(context: ProbeContext) -> Any:
    from ..providers.ifind_sdk import IFindClient

    return IFindClient(context.settings, sdk_module=context.module)


def _probe_history(context: ProbeContext) -> None:
    frame = _client(context).get_history_quotes(
        ["000001.SH"],
        context.as_of - timedelta(days=10),
        context.as_of,
        ["open", "high", "low", "close", "pre_close", "volume", "amount"],
    )
    if frame.empty:
        raise RuntimeError("history probe returned no rows")


def _probe_calendar(context: ProbeContext) -> None:
    days = _client(context).get_trading_calendar(
        context.as_of - timedelta(days=14), context.as_of, "CN"
    )
    if not days:
        raise RuntimeError("calendar probe returned no trading days")


def _probe_sector_universe(context: ProbeContext) -> None:
    frame = _client(context).use_ifind_universe().get_sector_universe()
    if frame.empty:
        raise RuntimeError("sector universe probe returned no rows")


def _probe_iwencai(context: ProbeContext) -> None:
    require_nonempty(context.module.THS_WC("上证指数最新价", ""))


def _probe_constituents(context: ProbeContext) -> None:
    # ``001005010`` behaves like the all-A-share block pool; a date-scoped call is a
    # safe read.  Format verified live: "YYYY-MM-DD;<blockID>".
    require_nonempty(
        context.module.THS_DP(
            "block",
            f"{context.as_of.isoformat()};001005010",
            "date:Y,thscode:Y,security_name:Y",
        )
    )


def _probe_realtime(context: ProbeContext) -> None:
    require_nonempty(context.module.THS_RQ("000001.SH", "open;high;low;close", ""))


def _probe_date_series(context: ProbeContext) -> None:
    frame = _client(context).get_index_date_series_quotes(
        ["000001.SH"], context.as_of - timedelta(days=30), context.as_of
    )
    if frame.empty:
        raise RuntimeError("THS_DS 日期序列探测未返回有效行")


def _probe_basic_data(context: ProbeContext) -> None:
    require_nonempty(
        context.module.THS_BD("000001.SZ", "ths_stock_short_name_stock", "")
    )


def _latest_cn_trading_day(context: ProbeContext) -> date:
    days = _client(context).get_trading_calendar(
        context.as_of - timedelta(days=14), context.as_of, "CN"
    )
    if not days:
        raise RuntimeError("calendar returned no usable date for capability probe")
    return max(days)


def _probe_report_query(context: ProbeContext) -> None:
    # Official iFind example: p03291 is the northbound holding report.
    target = _latest_cn_trading_day(context)
    require_nonempty(
        context.module.THS_DR(
            "p03291",
            f"date={target:%Y%m%d};blockname=001005260;iv_type=allcontract",
            "p03291_f002:Y",
        )
    )


def _probe_macro_economic(context: ProbeContext) -> None:
    # M001620253 is a documented EDB indicator.  The interval is deliberately short.
    require_nonempty(
        context.module.THS_EDB(
            "M001620253",
            "",
            (context.as_of - timedelta(days=366)).isoformat(),
            context.as_of.isoformat(),
        )
    )


def _probe_overseas_index(context: ProbeContext, code: str, label: str) -> None:
    frame = _client(context).get_index_date_series_quotes(
        [code], context.as_of - timedelta(days=30), context.as_of
    )
    if frame.empty:
        raise RuntimeError(f"{label}\u65e5\u671f\u5e8f\u5217\u63a2\u6d4b\u672a\u8fd4\u56de\u6709\u6548OHLC")


def _probe_sp500(context: ProbeContext) -> None:
    _probe_overseas_index(context, "SPX.GI", "\u6807\u666e500")


def _probe_dow_jones(context: ProbeContext) -> None:
    _probe_overseas_index(context, "DJI.GI", "\u9053\u743c\u65af\u5de5\u4e1a\u5e73\u5747")


def _probe_nasdaq100(context: ProbeContext) -> None:
    _probe_overseas_index(context, "NDX.GI", "\u7eb3\u65af\u8fbe\u514b100")


def _probe_phlx_semiconductor(context: ProbeContext) -> None:
    _probe_overseas_index(context, "SOX.GI", "\u8d39\u57ce\u534a\u5bfc\u4f53\u6307\u6570")


def _probe_hang_seng_tech(context: ProbeContext) -> None:
    _probe_overseas_index(context, "HSTECH.HI", "\u6052\u751f\u79d1\u6280")

CAPABILITIES: tuple[CapabilitySpec, ...] = (
    CapabilitySpec("history_quotes", "历史行情", ("THS_HQ",), _probe_history, _UNVERIFIED_ACCOUNT),
    CapabilitySpec(
        "realtime_quotes", "实时行情", ("THS_RQ",), _probe_realtime, _UNVERIFIED_ACCOUNT
    ),
    CapabilitySpec(
        "date_series", "指数日期序列", ("THS_DS",), _probe_date_series, _UNVERIFIED_ACCOUNT
    ),
    CapabilitySpec("basic_data", "基础数据", ("THS_BD",), _probe_basic_data, _UNVERIFIED_ACCOUNT),
    CapabilitySpec("report_query", "专题报表", ("THS_DR",), _probe_report_query, _UNVERIFIED_ACCOUNT),
    CapabilitySpec(
        "sector_universe",
        "板块列表",
        ("THS_WC",),
        _probe_sector_universe,
        _UNVERIFIED_ACCOUNT,
    ),
    CapabilitySpec(
        "sector_constituents",
        "板块成分股",
        ("THS_DataPool", "THS_DP"),
        _probe_constituents,
        _UNVERIFIED_ACCOUNT,
    ),
    CapabilitySpec(
        "trading_calendar", "交易日历", ("THS_DateQuery",), _probe_calendar, _UNVERIFIED_ACCOUNT
    ),
    CapabilitySpec(
        "announcements", "上市公司公告", ("THS_ReportQuery",), None, _UNPROBED_SIGNATURE
    ),
    CapabilitySpec("news", "财经资讯与新闻事件", ("THS_iEvent",), None, _NEWS_UNVERIFIED),
    CapabilitySpec(
        "iwencai_special", "问财与特色数据", ("THS_WC",), _probe_iwencai, _UNVERIFIED_ACCOUNT
    ),
    CapabilitySpec(
        "sp500_history",
        "\u6807\u666e500\u5386\u53f2OHLC\uff08\u4f9b\u5e94\u5546\u4ee3\u7801SPX.GI\uff0cTHS_DS/THS_WCQuery\uff09",
        ("THS_DS", "THS_WCQuery"),
        _probe_sp500,
        _UNVERIFIED_ACCOUNT,
    ),
    CapabilitySpec(
        "dow_jones_history",
        "\u9053\u743c\u65af\u5de5\u4e1a\u5e73\u5747\u5386\u53f2OHLC\uff08\u4f9b\u5e94\u5546\u4ee3\u7801DJI.GI\uff0cTHS_DS/THS_WCQuery\uff09",
        ("THS_DS", "THS_WCQuery"),
        _probe_dow_jones,
        _UNVERIFIED_ACCOUNT,
    ),
    CapabilitySpec(
        "nasdaq100_history",
        "\u7eb3\u65af\u8fbe\u514b100\u5386\u53f2OHLC\uff08\u4f9b\u5e94\u5546\u4ee3\u7801NDX.GI\uff09",
        ("THS_DS",),
        _probe_nasdaq100,
        _UNVERIFIED_ACCOUNT,
    ),
    CapabilitySpec(
        "phlx_semiconductor_history",
        "\u8d39\u57ce\u534a\u5bfc\u4f53\u6307\u6570\u5386\u53f2OHLC\uff08\u4f9b\u5e94\u5546\u4ee3\u7801SOX.GI\uff09",
        ("THS_DS",),
        _probe_phlx_semiconductor,
        _UNVERIFIED_ACCOUNT,
    ),
    CapabilitySpec(
        "hang_seng_tech_history",
        "\u6052\u751f\u79d1\u6280\u5386\u53f2OHLC\uff08\u4f9b\u5e94\u5546\u4ee3\u7801HSTECH.HK\uff09",
        ("THS_DS",),
        _probe_hang_seng_tech,
        _UNVERIFIED_ACCOUNT,
    ),
    CapabilitySpec("macro_economic", "宏观经济指标", ("THS_EDB",), _probe_macro_economic, _UNVERIFIED_ACCOUNT),
)


class IFindCapabilityService:
    """Probe the installed SDK and account, then emit a redacted capability report."""

    def __init__(
        self,
        settings: Settings,
        *,
        sdk_module: ModuleType | None = None,
        capabilities: tuple[CapabilitySpec, ...] = CAPABILITIES,
    ) -> None:
        self.settings = settings
        self._sdk_module = sdk_module
        self._capabilities = capabilities

    def _load_sdk(self) -> ModuleType | None:
        if self._sdk_module is not None:
            return self._sdk_module
        try:
            import importlib

            return importlib.import_module("iFinDPy")
        except ImportError:
            return None

    @staticmethod
    def _available(module: ModuleType, spec: CapabilitySpec) -> bool:
        return all(callable(getattr(module, name, None)) for name in spec.functions)

    def probe(self, *, login: bool = True, as_of: date | None = None) -> IFindCapabilityReport:
        """Return a capability report.

        With ``login=False`` (or missing credentials) only surface detection runs;
        every capability is reported ``verified=false`` because no call was made.
        """

        checked_at = datetime.now(UTC)
        target = as_of or checked_at.date()
        module = self._load_sdk()
        if module is None:
            return IFindCapabilityReport(
                checked_at=checked_at,
                sdk_available=False,
                login_success=False,
                login_reason="iFinDPy SDK 未安装",
                capabilities=tuple(
                    CapabilityResult(spec.key, spec.description, False, False, "iFinDPy SDK 未安装")
                    for spec in self._capabilities
                ),
            )

        login_success, login_reason = self._login(module, login)
        context = ProbeContext(module=module, settings=self.settings, as_of=target)
        results: list[CapabilityResult] = []
        try:
            for spec in self._capabilities:
                results.append(self._probe_one(spec, module, context, login_success))
        finally:
            if login_success:
                self._logout(module)
        return IFindCapabilityReport(
            checked_at=checked_at,
            sdk_available=True,
            login_success=login_success,
            login_reason=login_reason,
            capabilities=tuple(results),
        )

    def _probe_one(
        self,
        spec: CapabilitySpec,
        module: ModuleType,
        context: ProbeContext,
        login_success: bool,
    ) -> CapabilityResult:
        available = self._available(module, spec)
        if not available:
            return CapabilityResult(spec.key, spec.description, False, False, "SDK未提供该函数")
        if spec.probe is None:
            return CapabilityResult(spec.key, spec.description, True, False, spec.unverified_reason)
        if not login_success:
            return CapabilityResult(spec.key, spec.description, True, False, "未登录，无法实测")
        try:
            spec.probe(context)
        except Exception as exc:  # noqa: BLE001 - a failed probe must not abort others
            reason = redact_sensitive_data(str(exc)) or spec.unverified_reason
            logger.info(
                "ifind_capability_unverified",
                extra={"capability": spec.key, "reason_type": type(exc).__name__},
            )
            return CapabilityResult(spec.key, spec.description, True, False, str(reason))
        return CapabilityResult(spec.key, spec.description, True, True, None)

    def _login(self, module: ModuleType, login: bool) -> tuple[bool, str | None]:
        if not login:
            return False, "登录被显式跳过"
        username = self.settings.ifind_username
        password = self.settings.ifind_password
        if not username or not password:
            return False, "缺少IFIND_USERNAME或IFIND_PASSWORD"
        login_function = getattr(module, "THS_iFinDLogin", None)
        if not callable(login_function):
            return False, "SDK未提供THS_iFinDLogin"
        try:
            code = login_function(username.get_secret_value(), password.get_secret_value())
        except Exception as exc:  # noqa: BLE001 - login failure is reported, not raised
            return False, str(redact_sensitive_data(str(exc)) or "登录调用失败")
        if isinstance(code, int) and code != 0:
            return False, f"登录返回错误码 {code}"
        return True, None

    @staticmethod
    def _logout(module: ModuleType) -> None:
        logout_function = getattr(module, "THS_iFinDLogout", None)
        if callable(logout_function):
            try:
                logout_function()
            except Exception:  # noqa: BLE001 - best-effort cleanup
                logger.debug("ifind_logout_failed", exc_info=True)

    def write_report(self, report: IFindCapabilityReport, path: str | Path) -> Path:
        """Write the redacted report atomically and return the destination path."""

        import json

        destination = Path(path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        document = redact_sensitive_data(report.to_dict())
        temporary = destination.with_suffix(destination.suffix + ".tmp")
        temporary.write_text(
            json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary.replace(destination)
        return destination
