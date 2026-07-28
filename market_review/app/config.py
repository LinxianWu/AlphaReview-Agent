"""Typed, environment-only configuration.

Secrets deliberately use ``SecretStr`` and have no source-code defaults.  The
application can be run in mock mode without any external credentials.
"""

from __future__ import annotations

from enum import StrEnum
from functools import lru_cache
from typing import Any

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppEnvironment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"


class Settings(BaseSettings):
    """Runtime settings read from environment variables and an optional ``.env`` file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        populate_by_name=True,
    )

    app_env: AppEnvironment = AppEnvironment.DEVELOPMENT
    app_timezone: str = "Asia/Shanghai"
    auto_publish: bool = False
    mock_mode: bool = True

    database_url: str = "sqlite:///./data/market_review.db"
    redis_url: str = "redis://localhost:6379/0"

    ifind_username: SecretStr | None = None
    ifind_password: SecretStr | None = None
    ifind_transport: str = "python_sdk"
    ifind_timeout_seconds: float = Field(default=60.0, gt=0)
    ifind_max_retries: int = Field(default=3, ge=0, le=10)
    ifind_batch_size: int = Field(default=50, ge=1, le=500)
    ifind_code_separator: str = ","
    ifind_healthcheck_code: str | None = None

    news_sources_path: str = "config/news_sources.json"
    news_timeout_seconds: float = Field(default=10.0, gt=0)
    news_max_retries: int = Field(default=2, ge=0, le=10)
    news_lookback_days: int = Field(default=1, ge=0, le=14)
    news_summary_max_chars: int = Field(default=500, ge=1, le=2000)
    news_max_items: int = Field(default=60, ge=1, le=500)

    deepseek_api_key: SecretStr | None = None
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model_report: str = "deepseek-v4-pro"
    deepseek_model_fast: str = "deepseek-v4-flash"
    deepseek_report_thinking: bool = False
    deepseek_reasoning_effort: str = "high"
    deepseek_timeout_seconds: float = Field(default=300.0, gt=0)
    deepseek_max_retries: int = Field(default=2, ge=0, le=10)
    # A value of 0 leaves the provider output length uncapped.
    deepseek_report_max_tokens: int = Field(default=3000, ge=0, le=32768)
    deepseek_llm_context_max_chars: int = Field(default=8000, ge=2000, le=16000)


    @property
    def is_development(self) -> bool:
        return self.app_env in {AppEnvironment.DEVELOPMENT, AppEnvironment.TEST}

    @property
    def ifind_credentials_configured(self) -> bool:
        return bool(self.ifind_username and self.ifind_password)

    @property
    def deepseek_configured(self) -> bool:
        return bool(self.deepseek_api_key)

    def redacted_dict(self) -> dict[str, Any]:
        """Return settings suitable for diagnostics without leaking secrets."""
        values = self.model_dump()
        for field_name in (
            "ifind_username",
            "ifind_password",
            "deepseek_api_key",
        ):
            values[field_name] = "[REDACTED]" if values.get(field_name) else None
        return values


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    """Allow tests and long-running management commands to reload environment settings."""
    get_settings.cache_clear()
