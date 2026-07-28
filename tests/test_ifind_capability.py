"""Offline tests for the iFind capability detection service."""

from __future__ import annotations

import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from market_review.app.config import Settings
from market_review.app.services.ifind_capability import (
    CapabilitySpec,
    IFindCapabilityService,
    ProbeContext,
    require_nonempty,
)


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "mock_mode": False,
        "ifind_username": "unit-user",
        "ifind_password": "unit-pass",
    }
    base.update(overrides)
    return Settings(**base)


def _module(**functions: Any) -> ModuleType:
    module = ModuleType("fake_ifind")
    module.THS_iFinDLogin = lambda username, password: 0  # type: ignore[attr-defined]
    module.THS_iFinDLogout = lambda: 0  # type: ignore[attr-defined]
    for name, function in functions.items():
        setattr(module, name, function)
    return module


class _Frame:
    def __init__(self, empty: bool = False) -> None:
        self.empty = empty


def _ok_response() -> Any:
    return {"errorcode": 0, "data": _Frame(empty=False)}


def test_available_and_verified_reflect_functions_and_probes() -> None:
    def good_probe(_: ProbeContext) -> None:
        return None

    def bad_probe(_: ProbeContext) -> None:
        raise RuntimeError("boom token=abcdef")

    specs = (
        CapabilitySpec("alpha", "present+ok", ("THS_ALPHA",), good_probe),
        CapabilitySpec("beta", "present+fail", ("THS_BETA",), bad_probe),
        CapabilitySpec("gamma", "absent", ("THS_MISSING",), good_probe),
        CapabilitySpec("delta", "surface-only", ("THS_DELTA",), None, "未验证"),
    )
    module = _module(THS_ALPHA=lambda: None, THS_BETA=lambda: None, THS_DELTA=lambda: None)
    service = IFindCapabilityService(_settings(), sdk_module=module, capabilities=specs)

    report = service.probe(login=True)
    results = {item.key: item for item in report.capabilities}

    assert report.sdk_available is True
    assert report.login_success is True
    assert (results["alpha"].available, results["alpha"].verified) == (True, True)
    assert results["alpha"].reason is None
    # A failing probe is isolated and its message is redacted.
    assert (results["beta"].available, results["beta"].verified) == (True, False)
    assert "token=[REDACTED]" in str(results["beta"].reason)
    assert (results["gamma"].available, results["gamma"].verified) == (False, False)
    assert (results["delta"].available, results["delta"].verified) == (True, False)
    assert results["delta"].reason == "未验证"


def test_probes_are_skipped_without_login() -> None:
    specs = (CapabilitySpec("alpha", "d", ("THS_ALPHA",), lambda _: None),)
    module = _module(THS_ALPHA=lambda: None)
    service = IFindCapabilityService(_settings(), sdk_module=module, capabilities=specs)

    report = service.probe(login=False)

    only = report.capabilities[0]
    assert only.available is True
    assert only.verified is False
    assert report.login_success is False
    assert report.login_reason == "登录被显式跳过"


def test_missing_credentials_block_login_but_still_detect() -> None:
    specs = (CapabilitySpec("alpha", "d", ("THS_ALPHA",), lambda _: None),)
    module = _module(THS_ALPHA=lambda: None)
    service = IFindCapabilityService(
        _settings(ifind_username=None, ifind_password=None),
        sdk_module=module,
        capabilities=specs,
    )

    report = service.probe(login=True)

    assert report.login_success is False
    assert report.login_reason == "缺少IFIND_USERNAME或IFIND_PASSWORD"
    assert report.capabilities[0].available is True
    assert report.capabilities[0].verified is False


def test_missing_sdk_reports_everything_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib

    def _raise(name: str) -> ModuleType:
        raise ImportError(name)

    monkeypatch.setattr(importlib, "import_module", _raise)
    service = IFindCapabilityService(_settings())

    report = service.probe(login=True)

    assert report.sdk_available is False
    assert report.login_success is False
    assert all(not item.available and not item.verified for item in report.capabilities)


def test_write_report_is_atomic_and_redacted(tmp_path: Path) -> None:
    def leaky_probe(_: ProbeContext) -> None:
        raise RuntimeError("api_key=supersecret failed")

    specs = (CapabilitySpec("alpha", "d", ("THS_ALPHA",), leaky_probe),)
    module = _module(THS_ALPHA=lambda: None)
    service = IFindCapabilityService(_settings(), sdk_module=module, capabilities=specs)

    report = service.probe(login=True)
    destination = service.write_report(report, tmp_path / "nested" / "ifind_capabilities.json")

    document = json.loads(destination.read_text(encoding="utf-8"))
    assert document["sdk_available"] is True
    assert document["capabilities"]["alpha"]["verified"] is False
    assert "supersecret" not in destination.read_text(encoding="utf-8")
    assert "[REDACTED]" in document["capabilities"]["alpha"]["reason"]


def test_default_specs_detect_installed_function_names() -> None:
    # The default capability specs must key off real ``THS_*`` names; a module that
    # exposes only a subset must report exactly those as available.
    module = _module(
        THS_HQ=lambda *a, **k: None,
        THS_WC=lambda *a, **k: None,
        THS_DataPool=lambda *a, **k: None,
        THS_DP=lambda *a, **k: None,
        THS_iEvent=lambda *a, **k: None,
    )
    service = IFindCapabilityService(_settings(), sdk_module=module)

    report = service.probe(login=False)
    results = {item.key: item for item in report.capabilities}

    assert results["history_quotes"].available is True
    assert results["sector_universe"].available is True
    assert results["sector_constituents"].available is True
    assert results["news"].available is True
    # News stays explicitly unverified even when the function exists.
    assert results["news"].verified is False
    assert results["macro_economic"].available is False


def test_require_nonempty_rejects_errors_and_empty() -> None:
    with pytest.raises(RuntimeError):
        require_nonempty({"errorcode": -4210, "data": _Frame(empty=False)})
    with pytest.raises(RuntimeError):
        require_nonempty({"errorcode": 0, "data": _Frame(empty=True)})
    with pytest.raises(RuntimeError):
        require_nonempty({"errorcode": 0, "data": None})
    require_nonempty({"errorcode": 0, "data": _Frame(empty=False)})
