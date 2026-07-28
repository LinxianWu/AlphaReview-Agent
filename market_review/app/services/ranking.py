"""Deterministic sector-universe filtering and daily cross-sectional ranking."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from math import isfinite
from typing import Any


def _records(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if hasattr(value, "to_dict"):
        try:
            rows = value.to_dict(orient="records")
            if isinstance(rows, list):
                return [dict(row) for row in rows]
        except (TypeError, ValueError):
            pass
    if isinstance(value, Mapping):
        return [dict(value)]
    output: list[dict[str, Any]] = []
    for item in value:
        if isinstance(item, Mapping):
            output.append(dict(item))
        elif hasattr(item, "model_dump"):
            output.append(dict(item.model_dump()))
        elif hasattr(item, "dict"):
            output.append(dict(item.dict()))
        elif hasattr(item, "__dict__"):
            output.append(dict(vars(item)))
        else:
            raise TypeError(f"Unsupported ranking record: {type(item)!r}")
    return output


def _pick(row: Mapping[str, Any], *names: str) -> Any:
    lowered = {str(key).lower(): value for key, value in row.items()}
    for name in names:
        if name in row:
            return row[name]
        if name.lower() in lowered:
            return lowered[name.lower()]
    return None


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        output = float(value)
    except (TypeError, ValueError):
        return None
    return output if isfinite(output) else None


def _date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None:
        return None
    text = str(value).strip()
    for fmt in (None, "%Y%m%d", "%Y/%m/%d"):
        try:
            return (
                date.fromisoformat(text[:10])
                if fmt is None
                else datetime.strptime(text, fmt).date()
            )
        except ValueError:
            continue
    return None


def _category(value: Any) -> str:
    raw = str(value or "").strip().lower()
    return {
        "行业": "industry",
        "概念": "concept",
        "industry_index": "industry",
        "concept_index": "concept",
    }.get(raw, raw)


@dataclass(frozen=True)
class RankedSector:
    code: str
    name: str
    category: str
    trade_date: date | None
    close: float
    pre_close: float
    change_pct: float
    amount: float | None
    volume: float | None
    pure_rank: int
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["trade_date"] = self.trade_date.isoformat() if self.trade_date else None
        return result


@dataclass(frozen=True)
class RankingResult:
    review_date: date | None
    full_ranking: tuple[RankedSector, ...]
    top_gainers: tuple[RankedSector, ...]
    top_losers: tuple[RankedSector, ...]
    excluded_count: int
    warnings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def selected(self) -> tuple[RankedSector, ...]:
        return self.top_gainers + self.top_losers

    def to_dict(self) -> dict[str, Any]:
        return {
            "review_date": self.review_date.isoformat() if self.review_date else None,
            "full_ranking": [row.to_dict() for row in self.full_ranking],
            "top_gainers": [row.to_dict() for row in self.top_gainers],
            "top_losers": [row.to_dict() for row in self.top_losers],
            "excluded_count": self.excluded_count,
            "warnings": list(self.warnings),
        }


class RankingService:
    """Ranks only the configured industry/concept universe; never substitutes ranks."""

    def rank(
        self,
        rows: Any,
        *,
        review_date: date | datetime | str | None = None,
        top_n: int = 3,
        allowed_categories: Iterable[str] = ("industry", "concept"),
        excluded_codes: Iterable[str] = (),
        exclude_broad_market: bool = True,
    ) -> RankingResult:
        if top_n < 1:
            raise ValueError("top_n must be at least 1")
        expected_date = _date(review_date)
        allowed = {_category(item) for item in allowed_categories}
        excluded = {str(item).strip() for item in excluded_codes}
        normalized: list[dict[str, Any]] = []
        excluded_count = 0
        warnings: list[str] = []

        for source_index, row in enumerate(_records(rows)):
            code_raw = _pick(row, "code", "sector_code", "thscode", "symbol")
            code = str(code_raw).strip() if code_raw is not None else ""
            category = _category(_pick(row, "category", "sector_type", "type", "kind"))
            name = str(
                _pick(row, "name", "sector_name", "security_name", "display_name") or code
            ).strip()
            row_date = _date(_pick(row, "date", "trade_date", "as_of_date"))
            broad = bool(_pick(row, "is_broad_market", "broad_market", "is_broad"))
            if (
                not code
                or code in excluded
                or category not in allowed
                or (exclude_broad_market and broad)
            ):
                excluded_count += 1
                continue
            if expected_date and row_date != expected_date:
                excluded_count += 1
                continue
            close = _number(_pick(row, "close", "last", "close_price"))
            pre_close = _number(_pick(row, "pre_close", "prev_close", "previous_close"))
            if close is None or close <= 0 or pre_close is None or pre_close <= 0:
                excluded_count += 1
                continue
            amount = _number(_pick(row, "amount", "turnover", "value"))
            volume = _number(_pick(row, "volume", "vol"))
            normalized.append(
                {
                    "source_index": source_index,
                    "code": code,
                    "name": name,
                    "category": category,
                    "trade_date": row_date,
                    "close": close,
                    "pre_close": pre_close,
                    "change_pct": (close / pre_close - 1.0) * 100.0,
                    "amount": amount,
                    "volume": volume,
                    "raw": dict(row),
                }
            )

        # A duplicate feed must not turn one sector into two ranking slots.  We retain
        # the row with the largest turnover, then the latest input as deterministic tie-break.
        unique: dict[str, dict[str, Any]] = {}
        for item in normalized:
            prior = unique.get(item["code"])
            if prior is None or ((item["amount"] or -1.0), item["source_index"]) >= (
                (prior["amount"] or -1.0),
                prior["source_index"],
            ):
                unique[item["code"]] = item
        if len(unique) < len(normalized):
            warnings.append(f"Deduplicated {len(normalized) - len(unique)} repeated sector row(s).")
            excluded_count += len(normalized) - len(unique)

        ordered = sorted(
            unique.values(),
            key=lambda item: (-item["change_pct"], -(item["amount"] or 0.0), item["code"]),
        )
        ranked = tuple(
            RankedSector(
                code=item["code"],
                name=item["name"],
                category=item["category"],
                trade_date=item["trade_date"],
                close=round(item["close"], 8),
                pre_close=round(item["pre_close"], 8),
                change_pct=round(item["change_pct"], 6),
                amount=round(item["amount"], 4) if item["amount"] is not None else None,
                volume=round(item["volume"], 4) if item["volume"] is not None else None,
                pure_rank=position,
                raw=item["raw"],
            )
            for position, item in enumerate(ordered, start=1)
        )
        gainers = ranked[:top_n]
        losers = tuple(
            sorted(ranked, key=lambda item: (item.change_pct, -(item.amount or 0.0), item.code))[
                :top_n
            ]
        )
        if len(ranked) < top_n * 2:
            warnings.append(
                "Fewer than twice top_n valid sectors are available; gainers and losers may overlap."
            )
        if not ranked:
            warnings.append("No valid sectors were available after universe and freshness filters.")
        return RankingResult(
            expected_date, ranked, gainers, losers, excluded_count, tuple(warnings)
        )

    def select_top_movers(self, rows: Any, **kwargs: Any) -> RankingResult:
        return self.rank(rows, **kwargs)


SectorRankingService = RankingService


def rank_sectors(rows: Any, **kwargs: Any) -> RankingResult:
    return RankingService().rank(rows, **kwargs)
