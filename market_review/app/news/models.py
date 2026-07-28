"""Attribution-first news domain model shared across the news subsystem."""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from hashlib import sha256
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

__all__ = [
    "CausalConfidence",
    "NewsItem",
    "NewsModel",
    "Region",
    "SourceType",
    "content_hash",
    "normalize_title",
    "title_hash",
]

SourceType = Literal["ifind", "official", "rss", "public_api", "manual"]
Region = Literal[
    "china", "hong_kong", "united_states", "europe", "japan", "global", "other"
]
CausalConfidence = Literal["none", "low", "medium", "high"]

_WHITESPACE = re.compile(r"\s+")
_PUNCT_RUN = re.compile(r"([^\w\s])\1+")
# Common "— Source" / "｜来源" style suffixes appended by aggregators.  A slash is
# deliberately excluded so an inline "A/B" in the headline is not mistaken for one.
_SOURCE_SUFFIX = re.compile(r"\s*[-—|｜]{1,2}\s*[^-—|｜]{1,40}$")


def normalize_title(title: str) -> str:
    """Normalise a headline for hashing/dedup per the review rules.

    Unifies full/half-width forms and case, strips a trailing source suffix,
    collapses repeated punctuation, and removes insignificant whitespace.
    """

    folded = unicodedata.normalize("NFKC", title).strip().casefold()
    without_suffix = _SOURCE_SUFFIX.sub("", folded).strip() or folded
    collapsed = _PUNCT_RUN.sub(r"\1", without_suffix)
    return _WHITESPACE.sub("", collapsed)


def title_hash(title: str) -> str:
    return sha256(normalize_title(title).encode("utf-8")).hexdigest()


def content_hash(text: str | None) -> str | None:
    if text is None:
        return None
    normalized = _WHITESPACE.sub(" ", unicodedata.normalize("NFKC", text).strip().casefold())
    if not normalized:
        return None
    return sha256(normalized.encode("utf-8")).hexdigest()


class NewsModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class NewsItem(NewsModel):
    """A single attributed news/announcement item.

    Scores default to ``0.0`` and ``causal_confidence`` to ``"none"`` so an item is
    never treated as market-moving until scoring/matching has run explicitly.
    """

    id: str
    provider: str
    source: str
    source_type: SourceType

    title: str
    summary: str | None = None
    source_url: str
    published_at: datetime
    retrieved_at: datetime

    region: Region = "other"
    category: str = "uncategorized"
    language: str = "zh"

    related_codes: list[str] = Field(default_factory=list)
    related_sector_codes: list[str] = Field(default_factory=list)
    related_companies: list[str] = Field(default_factory=list)
    matched_keywords: list[str] = Field(default_factory=list)

    importance_score: float = 0.0
    relevance_score: float = 0.0
    credibility_score: float = 0.0
    causal_confidence: CausalConfidence = "none"

    title_hash: str = ""
    content_hash: str | None = None
    raw_metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("published_at", "retrieved_at")
    @classmethod
    def _require_timezone(cls, value: datetime) -> datetime:
        # A review must never place an item on the timeline without an explicit
        # timezone; naive datetimes silently drift across the 15:00 news window.
        if value.tzinfo is None:
            raise ValueError("news datetimes must be timezone-aware")
        return value

    @field_validator("credibility_score", "relevance_score")
    @classmethod
    def _bounded_unit(cls, value: float) -> float:
        if not 0.0 <= value <= 1.0:
            raise ValueError("credibility_score and relevance_score must be within [0, 1]")
        return value

    def model_post_init(self, _context: Any) -> None:
        # Backfill hashes deterministically so callers cannot forget them.
        if not self.title_hash:
            self.title_hash = title_hash(self.title)
        if self.content_hash is None and self.summary:
            self.content_hash = content_hash(self.summary)

    @property
    def is_attributable(self) -> bool:
        """True only when the item carries a usable source URL and publish time."""

        return bool(self.source_url.strip())
