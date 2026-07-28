"""Structured logging with recursive redaction of sensitive material."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any

from pydantic import SecretStr

SENSITIVE_FIELDS = frozenset(
    {
        "password",
        "passwd",
        "api_key",
        "token",
        "authorization",
        "cookie",
        "secret",
        "credential",
        "access_token",
    }
)
_SENSITIVE_KEY = re.compile(
    r"(?i)(password|passwd|api[_-]?key|token|authorization|cookie|secret|credential|access[_-]?token)"
)
_KEY_VALUE = re.compile(
    r"(?i)([\"']?(?:password|passwd|api[_-]?key|token|authorization|cookie|secret|credential|access[_-]?token)[\"']?\s*[:=]\s*)([\"']?)([^\s,}\]\"']+)([\"']?)"
)
_BEARER = re.compile(r"(?i)(bearer\s+)[^\s,;]+")
_REDACTED = "[REDACTED]"


def is_sensitive_key(key: object) -> bool:
    return bool(_SENSITIVE_KEY.search(str(key)))


def redact_sensitive_data(value: Any, *, key: object | None = None) -> Any:
    """Recursively redact common credential fields before a value reaches a log sink."""
    if key is not None and is_sensitive_key(key):
        return _REDACTED
    if isinstance(value, SecretStr):
        return _REDACTED
    if isinstance(value, Mapping):
        return {
            str(item_key): redact_sensitive_data(item_value, key=item_key)
            for item_key, item_value in value.items()
        }
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [redact_sensitive_data(item) for item in value]
    if isinstance(value, str):
        redacted = _KEY_VALUE.sub(r"\1" + _REDACTED, value)
        return _BEARER.sub(r"\1" + _REDACTED, redacted)
    if isinstance(value, (datetime, date, int, float, bool)) or value is None:
        return value
    return str(value)


class SensitiveDataFilter(logging.Filter):
    """Sanitise both rendered log messages and structured ``extra`` fields."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact_sensitive_data(record.getMessage())
        record.args = ()
        for key, value in tuple(record.__dict__.items()):
            if key not in {"msg", "args", "exc_info", "exc_text", "stack_info"}:
                record.__dict__[key] = redact_sensitive_data(value, key=key)
        return True


class JsonFormatter(logging.Formatter):
    """Small dependency-free JSON formatter for job and provider events."""

    _standard = frozenset(logging.makeLogRecord({}).__dict__)

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created).astimezone().isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_sensitive_data(record.getMessage()),
        }
        for key, value in record.__dict__.items():
            if key not in self._standard and not key.startswith("_"):
                payload[key] = redact_sensitive_data(value, key=key)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(level: str = "INFO", *, json_logs: bool = True) -> logging.Logger:
    """Configure the application logger once and return it.

    Existing third-party/root handlers are left untouched.  Only our marked
    handler is replaced, which keeps embedding applications in control.
    """
    logger = logging.getLogger("market_review")
    logger.setLevel(level.upper())
    logger.propagate = False
    for handler in tuple(logger.handlers):
        if getattr(handler, "_market_review_handler", False):
            logger.removeHandler(handler)

    handler = logging.StreamHandler()
    handler._market_review_handler = True  # type: ignore[attr-defined]
    handler.addFilter(SensitiveDataFilter())
    handler.setFormatter(
        JsonFormatter() if json_logs else logging.Formatter("%(levelname)s %(name)s %(message)s")
    )
    logger.addHandler(handler)
    return logger
