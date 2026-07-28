"""News subsystem: attribution-first collection, dedup, scoring, and matching.

Additive to the existing ``market_review.app.services.news`` helpers; the pipeline
is migrated onto this package incrementally.
"""

from __future__ import annotations

from .collection import (
    DEFAULT_LIQUIDITY_CATEGORIES,
    DEFAULT_MACRO_CATEGORIES,
    NewsCollectionResult,
    NewsCollectionService,
)
from .dedup import DedupGroup, DedupResult, NewsDeduplicator, canonical_url
from .http_providers import (
    JsonEndpointNewsProvider,
    OfficialWebsiteNewsProvider,
    PublicApiNewsProvider,
)
from .ifind_fetchers import make_ifind_announcement_fetcher
from .matching import (
    NewsSectorMatch,
    SectorKeywordSet,
    SectorMatcher,
    build_keyword_set,
)
from .models import (
    CausalConfidence,
    NewsItem,
    NewsModel,
    Region,
    SourceType,
    content_hash,
    normalize_title,
    title_hash,
)
from .providers import (
    IFindAnnouncementProvider,
    IFindNewsProvider,
    ManualNewsProvider,
    MockNewsProvider,
    NewsProvider,
    RssNewsProviderAdapter,
    make_news_id,
)
from .scoring import (
    DEFAULT_CREDIBILITY_TIERS,
    FORMAL_REVIEW_CREDIBILITY_FLOOR,
    ImportanceContext,
    NewsScorer,
    ScoringConfig,
)
from .sources import (
    NewsSourceConfig,
    ProviderKind,
    load_news_sources,
    parse_news_sources,
)

__all__ = [
    "CausalConfidence",
    "DEFAULT_CREDIBILITY_TIERS",
    "DEFAULT_LIQUIDITY_CATEGORIES",
    "DEFAULT_MACRO_CATEGORIES",
    "DedupGroup",
    "DedupResult",
    "FORMAL_REVIEW_CREDIBILITY_FLOOR",
    "IFindAnnouncementProvider",
    "IFindNewsProvider",
    "ImportanceContext",
    "JsonEndpointNewsProvider",
    "ManualNewsProvider",
    "MockNewsProvider",
    "NewsCollectionResult",
    "NewsCollectionService",
    "NewsDeduplicator",
    "NewsItem",
    "NewsModel",
    "NewsProvider",
    "NewsScorer",
    "NewsSectorMatch",
    "NewsSourceConfig",
    "OfficialWebsiteNewsProvider",
    "ProviderKind",
    "PublicApiNewsProvider",
    "Region",
    "RssNewsProviderAdapter",
    "ScoringConfig",
    "SectorKeywordSet",
    "SectorMatcher",
    "SourceType",
    "build_keyword_set",
    "canonical_url",
    "content_hash",
    "load_news_sources",
    "make_ifind_announcement_fetcher",
    "make_news_id",
    "normalize_title",
    "parse_news_sources",
    "title_hash",
]
