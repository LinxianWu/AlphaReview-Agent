"""Canonical, versioned facts snapshots used by every report/export surface."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, is_dataclass
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

_SENSITIVE_KEY_PARTS = (
    "password",
    "passwd",
    "api_key",
    "apikey",
    "token",
    "authorization",
    "cookie",
    "secret",
    "credential",
    "access_token",
)
_HEADER_CONTAINER_KEYS = {
    "headers",
    "request_headers",
    "http_headers",
    "auth",
    "authentication",
    "credentials",
}
_INLINE_SECRET = re.compile(
    r"(?i)\b(password|passwd|api[ _-]?key|access[ _-]?token|authorization|cookie|secret)\b\s*[:=]\s*[^\s,;]+"
)


def _plain(value: Any) -> Any:
    """Create a JSON-safe copy while preserving business values and removing model ties."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        # Real market/technical inputs can carry NaN or +/-inf (e.g. a long-window
        # moving average with insufficient history).  These are not JSON-representable,
        # so the JSON-safe boundary maps them to null rather than letting a downstream
        # ``allow_nan=False`` dump raise "Out of range float values".
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        # JSON has no Decimal: string avoids an accidental binary rounding mutation.
        return format(value, "f")
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if is_dataclass(value):
        return _plain(asdict(cast(Any, value)))
    if hasattr(value, "model_dump"):
        return _plain(value.model_dump())
    if hasattr(value, "to_dict"):
        try:
            return _plain(value.to_dict())
        except TypeError:
            pass
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(item) for item in value]
    if hasattr(value, "__dict__"):
        return _plain(vars(value))
    return str(value)


def _scrub_provenance(value: Any) -> Any:
    """Recursively retain safe provenance without retaining transport credentials.

    Facts are an immutable publication input, so keeping a request header object
    (even one that happens to be safe today) is unnecessary risk.  The function
    is deliberately conservative: credential-shaped keys and all header/auth
    containers become a marker instead of being copied into dated snapshots.
    """
    if isinstance(value, Mapping):
        safe: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            normalized = key_text.lower().replace("-", "_").replace(" ", "_")
            if normalized in _HEADER_CONTAINER_KEYS or any(
                part in normalized for part in _SENSITIVE_KEY_PARTS
            ):
                safe[key_text] = "[REDACTED]"
            else:
                safe[key_text] = _scrub_provenance(item)
        return safe
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_scrub_provenance(item) for item in value]
    if isinstance(value, str):
        return _INLINE_SECRET.sub("[REDACTED]", value)
    return value


def canonical_json(value: Any) -> str:
    return json.dumps(
        _plain(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def facts_version(value: Mapping[str, Any]) -> str:
    payload = dict(_plain(value))
    payload.pop("facts_version", None)
    return sha256(canonical_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class FactsSnapshot:
    """An immutable-at-the-boundary facts document and its content address."""

    payload: dict[str, Any]
    facts_version: str

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = json.loads(canonical_json(self.payload))
        result["facts_version"] = self.facts_version
        return result

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(
            self.to_dict(), ensure_ascii=False, sort_keys=True, indent=indent, allow_nan=False
        )

    def write_json(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_text(self.to_json() + "\n", encoding="utf-8")
        temporary.replace(target)
        return target


class FactSnapshotService:
    """Builds a stable facts document before prose generation or document export."""

    SCHEMA_VERSION = "1.0"

    def build(
        self,
        *,
        review_date: date | datetime | str,
        market: Any = None,
        ranking: Any = None,
        selected_sectors: Any = None,
        technicals: Any = None,
        news: Any = None,
        news_matches: Any = None,
        data_quality: Any = None,
        provenance: Mapping[str, Any] | None = None,
        extras: Mapping[str, Any] | None = None,
        schema_version: str | None = None,
    ) -> FactsSnapshot:
        date_text = _plain(review_date)
        if isinstance(date_text, str):
            date_text = date_text[:10]
        ranking_value = (
            _plain(ranking)
            if ranking is not None
            else {"full_ranking": [], "top_gainers": [], "top_losers": []}
        )
        if selected_sectors is None and isinstance(ranking_value, Mapping):
            selected_sectors = list(ranking_value.get("top_gainers", [])) + list(
                ranking_value.get("top_losers", [])
            )
        # Deliberately never place request headers, credentials, or raw provider
        # config in facts.  This has to be recursive because provider metadata
        # often nests headers beneath a transport or request object.
        safe_provenance = _scrub_provenance(_plain(provenance or {}))
        payload: dict[str, Any] = {
            "schema_version": schema_version or self.SCHEMA_VERSION,
            "review_date": date_text,
            "market": _plain(market if market is not None else []),
            "ranking": ranking_value,
            "selected_sectors": _plain(selected_sectors if selected_sectors is not None else []),
            "technicals": _plain(technicals if technicals is not None else {}),
            "news": _plain(news if news is not None else []),
            "news_matches": _plain(news_matches if news_matches is not None else []),
            "data_quality": _plain(data_quality if data_quality is not None else {}),
            "provenance": safe_provenance,
        }
        if extras:
            for key, value in _plain(extras).items():
                if key not in {"facts_version", "schema_version", "review_date"}:
                    payload[key] = value
        payload = json.loads(canonical_json(payload))
        return FactsSnapshot(payload=payload, facts_version=facts_version(payload))

    def from_mapping(self, value: Mapping[str, Any] | FactsSnapshot) -> FactsSnapshot:
        if isinstance(value, FactsSnapshot):
            return value
        payload = dict(_plain(value))
        supplied_version = str(payload.pop("facts_version", "") or "")
        computed = facts_version(payload)
        if supplied_version and supplied_version != computed:
            raise ValueError("Facts snapshot version does not match its content")
        return FactsSnapshot(json.loads(canonical_json(payload)), computed)

    ensure = from_mapping


def build_facts(**kwargs: Any) -> FactsSnapshot:
    return FactSnapshotService().build(**kwargs)
