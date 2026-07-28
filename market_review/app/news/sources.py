"""News-source configuration model and loader.

Sources are declared in ``config/news_sources.yaml`` (YAML per the review spec) but
the parser accepts an already-decoded mapping so it stays unit-testable without a
YAML dependency.  Example URLs shipped in the repo are treated as *disabled until
verified*: an operator must set ``enabled: true`` after confirming the endpoint and
its terms of use.  No source URL here is presumed authoritative merely by existing.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, field_validator

from ..exceptions import ConfigurationError
from .models import NewsModel, Region, SourceType

__all__ = [
    "NewsSourceConfig",
    "ProviderKind",
    "load_news_sources",
    "parse_news_sources",
]

ProviderKind = Literal[
    "ifind_news",
    "ifind_announcement",
    "official_website",
    "rss",
    "public_api",
    "manual",
    "mock",
]

# The provider a source declares implies where its items come from and therefore the
# ``source_type`` recorded on every item it produces.
_PROVIDER_SOURCE_TYPE: dict[ProviderKind, SourceType] = {
    "ifind_news": "ifind",
    "ifind_announcement": "ifind",
    "official_website": "official",
    "rss": "rss",
    "public_api": "public_api",
    "manual": "manual",
    "mock": "official",
}


class NewsSourceConfig(NewsModel):
    id: str
    name: str
    provider: ProviderKind
    base_url: str | None = None
    enabled: bool = False
    region: Region = "other"
    credibility_tier: str = "ordinary_media"
    categories: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    fetch_interval_minutes: int = Field(default=60, ge=1, le=1440)
    priority: int = Field(default=50, ge=0, le=100)

    @field_validator("base_url")
    @classmethod
    def _https_only(cls, value: str | None) -> str | None:
        if value is None:
            return None
        candidate = value.strip()
        if candidate and not candidate.lower().startswith("https://"):
            raise ValueError("news source base_url must be an https:// URL")
        return candidate or None

    @property
    def source_type(self) -> SourceType:
        return _PROVIDER_SOURCE_TYPE.get(self.provider, "official")

    @property
    def requires_network(self) -> bool:
        return self.provider in {"official_website", "rss", "public_api"}


def parse_news_sources(payload: Mapping[str, Any]) -> tuple[NewsSourceConfig, ...]:
    """Validate a decoded config mapping into source models (pure, no file I/O)."""

    raw_sources = payload.get("sources")
    if not isinstance(raw_sources, Sequence) or isinstance(raw_sources, (str, bytes)):
        raise ConfigurationError("news source configuration must contain a sources list")
    sources: list[NewsSourceConfig] = []
    seen_ids: set[str] = set()
    for position, row in enumerate(raw_sources, start=1):
        if not isinstance(row, Mapping):
            raise ConfigurationError(f"news source entry {position} must be a mapping")
        try:
            source = NewsSourceConfig(**row)
        except Exception as exc:  # noqa: BLE001 - surface a config error, not a stack trace
            raise ConfigurationError(f"news source entry {position} is invalid: {exc}") from exc
        if source.id in seen_ids:
            raise ConfigurationError(f"duplicate news source id: {source.id}")
        if source.requires_network and not source.base_url:
            raise ConfigurationError(f"news source {source.id} requires a base_url")
        seen_ids.add(source.id)
        sources.append(source)
    return tuple(sources)


def _decode(path: Path) -> Mapping[str, Any]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in {".yaml", ".yml"}:
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover - depends on optional dependency
            raise ConfigurationError(
                "PyYAML is required to read a .yaml news-source file; install pyyaml"
            ) from exc
        decoded = yaml.safe_load(text)
    else:
        decoded = json.loads(text)
    if not isinstance(decoded, Mapping):
        raise ConfigurationError("news source configuration must decode to a mapping")
    return decoded


def load_news_sources(path: str | Path) -> tuple[NewsSourceConfig, ...]:
    """Load and validate a YAML (or JSON) news-source configuration file."""

    source_path = Path(path)
    try:
        payload = _decode(source_path)
    except OSError as exc:
        raise ConfigurationError(
            f"news source configuration is unavailable: {source_path}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise ConfigurationError(
            f"news source configuration is invalid JSON: {source_path}"
        ) from exc
    return parse_news_sources(payload)
