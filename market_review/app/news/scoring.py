"""Config-driven news credibility, importance, and relevance scoring.

Weights live in one place (:class:`ScoringConfig`) rather than scattered as magic
numbers.  Credibility gates which items may enter the formal review; importance and
relevance order what remains.  Nothing here infers causality — that stays a labelled,
human-auditable judgment on the item itself.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .models import NewsItem

__all__ = [
    "ScoringConfig",
    "NewsScorer",
    "DEFAULT_CREDIBILITY_TIERS",
    "FORMAL_REVIEW_CREDIBILITY_FLOOR",
]

FORMAL_REVIEW_CREDIBILITY_FLOOR = 0.80

# Source tier -> credibility. Tiers are assigned by the collector when it knows the
# source; unknown/self-media/social deliberately sit below the formal-review floor.
DEFAULT_CREDIBILITY_TIERS: dict[str, float] = {
    "official_government": 1.00,
    "exchange": 1.00,
    "listed_company": 1.00,
    "international_official": 1.00,
    "ifind": 0.95,
    "licensed_media": 0.90,
    "ordinary_media": 0.70,
    "self_media_unconfirmed": 0.40,
    "social_rumor": 0.10,
}


@dataclass(frozen=True)
class ScoringConfig:
    credibility_tiers: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_CREDIBILITY_TIERS)
    )
    credibility_floor: float = FORMAL_REVIEW_CREDIBILITY_FLOOR
    # importance = source + macro + sector_relevance + recency + confirmation
    source_weight: float = 0.30
    macro_weight: float = 0.25
    liquidity_weight: float = 0.15
    sector_relevance_weight: float = 0.20
    recency_weight: float = 0.10
    confirmation_weight: float = 0.05
    recency_half_life_hours: float = 24.0
    max_confirmation_sources: int = 5


@dataclass(frozen=True)
class ImportanceContext:
    """What the scorer needs to know about an item beyond its own fields."""

    is_macro_policy: bool = False
    affects_market_liquidity: bool = False
    sector_relevance: float = 0.0  # 0..1 relevance to a top/bottom sector
    confirmation_sources: int = 1
    now: datetime | None = None


class NewsScorer:
    def __init__(self, config: ScoringConfig | None = None) -> None:
        self.config = config or ScoringConfig()

    def credibility_for(self, tier: str) -> float:
        return self.config.credibility_tiers.get(tier, 0.0)

    def passes_formal_review(self, item: NewsItem) -> bool:
        """Formal review only admits attributable items at/above the floor."""

        return item.is_attributable and item.credibility_score >= self.config.credibility_floor

    def _recency_factor(self, item: NewsItem, now: datetime) -> float:
        age_hours = max((now - item.published_at).total_seconds() / 3600.0, 0.0)
        half_life = max(self.config.recency_half_life_hours, 1e-6)
        return float(0.5 ** (age_hours / half_life))

    def importance(self, item: NewsItem, context: ImportanceContext) -> float:
        config = self.config
        now = context.now or item.retrieved_at
        confirmation = min(
            max(context.confirmation_sources, 1), config.max_confirmation_sources
        )
        confirmation_factor = (confirmation - 1) / max(config.max_confirmation_sources - 1, 1)
        score = (
            config.source_weight * item.credibility_score
            + config.macro_weight * (1.0 if context.is_macro_policy else 0.0)
            + config.liquidity_weight * (1.0 if context.affects_market_liquidity else 0.0)
            + config.sector_relevance_weight * _clamp_unit(context.sector_relevance)
            + config.recency_weight * self._recency_factor(item, now)
            + config.confirmation_weight * confirmation_factor
        )
        return round(score, 6)

    def score(self, item: NewsItem, context: ImportanceContext) -> NewsItem:
        """Return a copy with importance/relevance filled in (credibility preset)."""

        return item.model_copy(
            update={
                "importance_score": self.importance(item, context),
                "relevance_score": _clamp_unit(context.sector_relevance),
            }
        )


def _clamp_unit(value: float) -> float:
    return 0.0 if value < 0.0 else 1.0 if value > 1.0 else value
