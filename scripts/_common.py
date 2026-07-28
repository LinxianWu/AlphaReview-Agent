"""Shared safe helpers for executable maintenance scripts."""

from __future__ import annotations

import json
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from market_review.app.config import Settings, get_settings  # noqa: E402
from market_review.app.logging_config import redact_sensitive_data  # noqa: E402


def emit(payload: dict[str, Any]) -> None:
    """Print only a recursively redacted JSON status document."""

    print(
        json.dumps(redact_sensitive_data(payload), ensure_ascii=False, default=str, sort_keys=True)
    )


def parse_date(value: str | date | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def settings_for_mode(settings: Settings, *, mock: bool | None) -> Settings:
    return settings if mock is None else settings.model_copy(update={"mock_mode": mock})


def build_market_provider(settings: Settings, *, real: bool, as_of_date: date | None = None) -> Any:
    if real:
        if not settings.ifind_credentials_configured:
            raise RuntimeError("real iFind verification requires IFIND_USERNAME and IFIND_PASSWORD")
        from market_review.app.providers.ifind_sdk import IFindClient

        return IFindClient(settings)
    from market_review.app.providers.mock import MockProvider

    return MockProvider(as_of_date=as_of_date)


def build_pipeline(settings: Settings) -> Any:
    """Construct the pipeline for direct iFind or deterministic mock collection."""

    from market_review.app.pipeline import DailyReviewPipeline

    return DailyReviewPipeline(settings=settings)


def inside_project(path: str | Path) -> Path:
    target = Path(path)
    resolved = (PROJECT_ROOT / target).resolve() if not target.is_absolute() else target.resolve()
    if not resolved.is_relative_to(PROJECT_ROOT):
        raise ValueError("output path must stay inside the project directory")
    return resolved


def compact_result(value: Any) -> dict[str, Any]:
    """Provide a diagnostic summary rather than echoing report bodies or provider payloads."""

    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    elif hasattr(value, "to_dict"):
        value = value.to_dict()
    if isinstance(value, dict):
        preferred = {
            key: value.get(key)
            for key in (
                "review_date",
                "status",
                "version",
                "facts_version",
                "report_version",
                "is_mock",
            )
            if key in value
        }
        return preferred or {
            "result_type": "mapping",
            "keys": sorted(str(key) for key in value)[:20],
        }
    return {"result_type": type(value).__name__}


def current_settings() -> Settings:
    return get_settings()
