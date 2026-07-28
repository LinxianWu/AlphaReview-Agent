"""Verified iFind fetchers that turn the fail-closed news providers into real ones.

Only the announcement path (``THS_ReportQuery``) has been verified against the live
account (2026-07-22): it returns ``reportTitle`` / ``reportDate`` / ``ctime`` / ``pdfURL``
per security.  A general financial-news feed (``THS_iEvent``) is NOT yet verified — its
parameter contract returns ``-209 params error`` — so no fetcher is offered for it and
``IFindNewsProvider`` stays fail-closed by design.

The announcement fetcher is deliberately *not* auto-wired into the daily pipeline: a
desk enables it by injecting it into :class:`IFindAnnouncementProvider`, choosing which
security codes to watch.  It never fabricates data and skips any row lacking an
attributable title/URL/time.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from .models import NewsItem
from .providers import make_news_id

logger = logging.getLogger("market_review.news.ifind")

__all__ = ["make_ifind_announcement_fetcher"]

# Verified live output contract for THS_ReportQuery (see module docstring).
_ANNOUNCEMENT_OUTPUT = "thscode:Y,reportDate:Y,reportTitle:Y,pdfURL:Y,ctime:Y"


def _rows(response: Any) -> list[dict[str, Any]]:
    error = response.get("errorcode") if isinstance(response, Mapping) else getattr(
        response, "errorcode", None
    )
    if isinstance(error, int) and error not in (0,):
        message = getattr(response, "errmsg", "") or (
            response.get("errmsg") if isinstance(response, Mapping) else ""
        )
        raise RuntimeError(f"THS_ReportQuery errorcode={error}: {str(message)[:120]}")
    data = response.get("data") if isinstance(response, Mapping) else getattr(response, "data", None)
    if data is None:
        return []
    if hasattr(data, "to_dict"):
        records = data.to_dict(orient="records")
        return [dict(record) for record in records]
    if isinstance(data, Sequence) and not isinstance(data, (str, bytes)):
        return [dict(item) for item in data if isinstance(item, Mapping)]
    return []


def _parse_published(row: Mapping[str, Any], tz: ZoneInfo) -> datetime | None:
    raw_ctime = str(row.get("ctime") or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(raw_ctime, fmt).replace(tzinfo=tz)
        except ValueError:
            continue
    raw_date = str(row.get("reportDate") or "").strip()
    try:
        return datetime.strptime(raw_date[:10], "%Y-%m-%d").replace(tzinfo=tz)
    except ValueError:
        return None


def make_ifind_announcement_fetcher(
    sdk_module: Any,
    codes: Sequence[str],
    *,
    timezone: str = "Asia/Shanghai",
    source_name: str = "同花顺公告 (iFind)",
    credibility_score: float = 1.0,
) -> Callable[[datetime, datetime], list[NewsItem]]:
    """Return a ``(start, end) -> list[NewsItem]`` announcement fetcher for ``codes``.

    Inject the result into :class:`IFindAnnouncementProvider` to make it real.  Each
    listed-company filing becomes an attributed :class:`NewsItem` (``source_type="ifind"``)
    only when it carries a title, a bare ``pdfURL``, and a parseable timestamp inside the
    requested window; anything else is skipped rather than guessed.
    """

    watch = [code.strip() for code in codes if code.strip()]
    tz = ZoneInfo(timezone)

    def _fetch(start_time: datetime, end_time: datetime) -> list[NewsItem]:
        begin = start_time.astimezone(tz).date().isoformat()
        end = end_time.astimezone(tz).date().isoformat()
        retrieved = datetime.now(UTC)
        items: list[NewsItem] = []
        seen: set[str] = set()
        for code in watch:
            response = sdk_module.THS_ReportQuery(
                code, f"beginDate:{begin},endDate:{end}", _ANNOUNCEMENT_OUTPUT
            )
            for row in _rows(response):
                title = str(row.get("reportTitle") or "").strip()
                url = str(row.get("pdfURL") or "").strip()
                if not title or not url or any(ch.isspace() for ch in url):
                    continue
                published = _parse_published(row, tz)
                if published is None or not start_time <= published <= end_time:
                    continue
                if url in seen:
                    continue
                seen.add(url)
                items.append(
                    NewsItem(
                        id=make_news_id(url, title, published),
                        provider="ifind_announcement",
                        source=source_name,
                        source_type="ifind",
                        title=title,
                        summary=None,
                        source_url=url,
                        published_at=published,
                        retrieved_at=retrieved,
                        region="china",
                        category="announcement",
                        credibility_score=credibility_score,
                        related_codes=[str(row.get("thscode") or code).strip()],
                        raw_metadata={"report_date": str(row.get("reportDate") or "")},
                    )
                )
        return items

    return _fetch
