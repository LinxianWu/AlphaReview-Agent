"""Safety tests for environment configuration and structured log redaction."""

from __future__ import annotations

import json
import logging

import pytest
from market_review.app.config import get_settings, reset_settings_cache
from market_review.app.logging_config import (
    JsonFormatter,
    SensitiveDataFilter,
    redact_sensitive_data,
)


def test_settings_keep_secrets_out_of_diagnostics_and_reload_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IFIND_USERNAME", "unit-ifind-user")
    monkeypatch.setenv("IFIND_PASSWORD", "unit-ifind-password")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-deepseek-key")
    reset_settings_cache()
    try:
        settings = get_settings()
        assert settings.ifind_credentials_configured is True
        assert settings.deepseek_configured is True
        assert settings.ifind_password is not None
        assert settings.ifind_password.get_secret_value() == "unit-ifind-password"

        diagnostic = settings.redacted_dict()
        rendered = json.dumps(diagnostic, default=str)
        assert "unit-ifind-user" not in rendered
        assert "unit-ifind-password" not in rendered
        assert "unit-deepseek-key" not in rendered
        assert diagnostic["ifind_username"] == "[REDACTED]"
        assert diagnostic["ifind_password"] == "[REDACTED]"
        assert diagnostic["deepseek_api_key"] == "[REDACTED]"
    finally:
        reset_settings_cache()


def test_recursive_log_redaction_covers_structured_fields_and_bearer_text() -> None:
    raw = {
        "password": "unit-password",
        "nested": {"Authorization": "Bearer unit-token", "items": [{"api_key": "unit-key"}]},
        "message": "request token=unit-token bearer unit-bearer",
    }
    redacted = redact_sensitive_data(raw)
    rendered = json.dumps(redacted, ensure_ascii=False)
    for forbidden in ("unit-password", "unit-token", "unit-key", "unit-bearer"):
        assert forbidden not in rendered
    assert redacted["password"] == "[REDACTED]"
    assert redacted["nested"]["Authorization"] == "[REDACTED]"


def test_json_log_filter_never_emits_secret_like_values() -> None:
    record = logging.makeLogRecord(
        {
            "name": "market_review.tests",
            "levelno": logging.INFO,
            "levelname": "INFO",
            "msg": "provider authorization=unit-log-token",
            "api_key": "unit-log-key",
            "safe": "visible",
        }
    )
    assert SensitiveDataFilter().filter(record) is True
    encoded = JsonFormatter().format(record)
    assert "unit-log-token" not in encoded
    assert "unit-log-key" not in encoded
    assert "visible" in encoded
