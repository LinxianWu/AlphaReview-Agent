"""News normalization, attribution-preserving deduplication, and sector matching."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time
from difflib import SequenceMatcher
from hashlib import sha256
from re import sub
from typing import Any
from urllib.parse import urlparse


def _pick(row: Mapping[str, Any], *names: str) -> Any:
    lowered = {str(key).lower(): value for key, value in row.items()}
    for name in names:
        if name in row:
            return row[name]
        if name.lower() in lowered:
            return lowered[name.lower()]
    return None


def _datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=UTC)
    if value is None:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except ValueError:
        for pattern in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y%m%d"):
            try:
                return datetime.strptime(text, pattern).replace(tzinfo=UTC)
            except ValueError:
                continue
    return None


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        try:
            return datetime.strptime(str(value), "%Y%m%d").date()
        except ValueError:
            return None


def _clean_title(value: str) -> str:
    return sub(r"\s+", "", sub(r"[\W_]+", "", value.lower(), flags=0))


def _tokens(value: str) -> set[str]:
    normalized = _clean_title(value)
    if len(normalized) < 2:
        return {normalized} if normalized else set()
    return {normalized[index : index + 2] for index in range(len(normalized) - 1)}


def _source_is_valid(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


@dataclass(frozen=True)
class NewsItem:
    title: str
    source: str
    published_at: datetime
    url: str
    summary: str = ""
    category: str | None = None
    region: str | None = None
    is_mock: bool = False
    item_id: str | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["published_at"] = self.published_at.isoformat()
        return result


@dataclass(frozen=True)
class NewsMatch:
    sector_code: str
    sector_name: str
    news: NewsItem
    matched_terms: tuple[str, ...]
    score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "sector_code": self.sector_code,
            "sector_name": self.sector_name,
            "news": self.news.to_dict(),
            "matched_terms": list(self.matched_terms),
            "score": self.score,
        }


class NewsService:
    """Keeps original source, timestamp, and URL; it does not infer causality."""

    def normalize_items(
        self,
        items: Iterable[Mapping[str, Any] | Any],
        *,
        review_date: date | datetime | str | None = None,
        lookback_days: int | None = 1,
        semantic_similarity: float = 0.86,
        require_source_url: bool = True,
    ) -> list[NewsItem]:
        target_date = _as_date(review_date)
        candidates: list[NewsItem] = []
        for source_row in items:
            if isinstance(source_row, Mapping):
                row = dict(source_row)
            elif hasattr(source_row, "model_dump"):
                row = dict(source_row.model_dump())
            elif hasattr(source_row, "dict"):
                row = dict(source_row.dict())
            else:
                row = dict(vars(source_row))
            title = str(_pick(row, "title", "headline", "name") or "").strip()
            source = str(_pick(row, "source", "provider", "publisher") or "").strip()
            url = str(_pick(row, "url", "link", "original_url", "source_url") or "").strip()
            published_at = _datetime(
                _pick(row, "published_at", "published_time", "publish_time", "datetime", "time")
            )
            if not title or not source or not url or published_at is None:
                continue
            if require_source_url and not _source_is_valid(url):
                continue
            if target_date:
                item_date = published_at.date()
                if item_date > target_date:
                    continue
                if lookback_days is not None and (target_date - item_date).days > lookback_days:
                    continue
            is_mock = bool(_pick(row, "is_mock", "mock", "simulated")) or urlparse(
                url
            ).netloc.endswith("example.invalid")
            item_id = _pick(row, "id", "item_id", "guid")
            candidates.append(
                NewsItem(
                    title=title,
                    source=source,
                    published_at=published_at,
                    url=url,
                    summary=str(_pick(row, "summary", "description", "content") or "").strip(),
                    category=str(_pick(row, "category", "topic") or "").strip() or None,
                    region=str(_pick(row, "region", "market") or "").strip() or None,
                    is_mock=is_mock,
                    item_id=str(item_id) if item_id is not None else None,
                    raw=row,
                )
            )

        candidates.sort(
            key=lambda item: (item.published_at, item.source, item.title, item.url), reverse=True
        )
        retained: list[NewsItem] = []
        seen_titles: set[str] = set()
        for candidate in candidates:
            title_key = _clean_title(candidate.title)
            if not title_key or title_key in seen_titles:
                continue
            is_duplicate = False
            for prior in retained:
                similarity = SequenceMatcher(
                    None, _clean_title(candidate.title), _clean_title(prior.title)
                ).ratio()
                left, right = _tokens(candidate.title), _tokens(prior.title)
                jaccard = len(left & right) / len(left | right) if left or right else 0.0
                if max(similarity, jaccard) >= semantic_similarity:
                    is_duplicate = True
                    break
            if not is_duplicate:
                retained.append(candidate)
                seen_titles.add(title_key)
        return retained

    def match_to_sectors(
        self,
        news_items: Iterable[NewsItem | Mapping[str, Any]],
        sectors: Iterable[Mapping[str, Any] | Any],
        *,
        aliases: Mapping[str, Iterable[str]] | None = None,
        minimum_score: float = 1.0,
    ) -> list[NewsMatch]:
        prepared_news = [
            item
            if isinstance(item, NewsItem)
            else self.normalize_items([item], lookback_days=None)[0]
            for item in news_items
        ]
        aliases = aliases or {}
        matches: list[NewsMatch] = []
        for sector_item in sectors:
            row = dict(sector_item) if isinstance(sector_item, Mapping) else dict(vars(sector_item))
            code = str(_pick(row, "code", "sector_code", "thscode", "symbol") or "").strip()
            name = str(_pick(row, "name", "sector_name", "display_name") or code).strip()
            terms = [
                name,
                *[str(item).strip() for item in aliases.get(code, aliases.get(name, ()))],
            ]
            terms = [term for term in terms if len(term) >= 2]
            if not code or not terms:
                continue
            for item in prepared_news:
                haystack = f"{item.title}\n{item.summary}".lower()
                matched = tuple(term for term in terms if term.lower() in haystack)
                if not matched:
                    continue
                score = float(sum(len(term) for term in matched))
                if score >= minimum_score:
                    matches.append(NewsMatch(code, name, item, matched, round(score, 4)))
        return sorted(
            matches,
            key=lambda match: (
                -match.score,
                match.sector_code,
                match.news.published_at,
                match.news.url,
            ),
        )

    def mock_items(
        self, review_date: date | datetime | str, sectors: Iterable[Mapping[str, Any] | Any] = ()
    ) -> list[NewsItem]:
        """Return visibly simulated, source-attributed fixture news without real-world claims."""
        day = _as_date(review_date)
        if day is None:
            raise ValueError("review_date is required for deterministic mock news")
        names: list[str] = []
        for sector in sectors:
            row = dict(sector) if isinstance(sector, Mapping) else dict(vars(sector))
            name = str(_pick(row, "name", "sector_name", "display_name", "code") or "").strip()
            if name and name not in names:
                names.append(name)
        if not names:
            names = ["模拟行业板块", "模拟概念板块"]
        raw_items: list[dict[str, Any]] = []
        for index, name in enumerate(names[:12]):
            digest = sha256(f"{day.isoformat()}:{name}".encode()).hexdigest()[:12]
            raw_items.append(
                {
                    "title": f"【模拟新闻】{name}公开信息整理（仅用于演示）",
                    "summary": "此条目为离线 Mock 数据，用于验证新闻归档、来源展示和板块匹配，不代表真实新闻或投资判断。",
                    "source": "Mock News Provider (simulated)",
                    "published_at": datetime.combine(
                        day, time(17, min(index * 3, 59)), tzinfo=UTC
                    ).isoformat(),
                    "url": f"https://example.invalid/mock-news/{day.isoformat()}/{digest}",
                    "is_mock": True,
                }
            )
        return self.normalize_items(raw_items, review_date=day, lookback_days=0)

    normalize = normalize_items
    match = match_to_sectors


def normalize_news(items: Iterable[Mapping[str, Any] | Any], **kwargs: Any) -> list[NewsItem]:
    return NewsService().normalize_items(items, **kwargs)
