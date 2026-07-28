"""Local facts/report validation that never delegates numerical truth to an LLM."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, cast
from urllib.parse import urlparse

from .facts import FactSnapshotService, FactsSnapshot, canonical_json, facts_version


@dataclass(frozen=True)
class ValidationIssue:
    code: str
    severity: str
    message: str
    path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ValidationReport:
    subject: str
    issues: tuple[ValidationIssue, ...] = field(default_factory=tuple)

    @property
    def errors(self) -> tuple[ValidationIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity == "error")

    @property
    def is_valid(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "subject": self.subject,
            "is_valid": self.is_valid,
            "issues": [item.to_dict() for item in self.issues],
        }


def _plain(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if is_dataclass(value):
        return _plain(asdict(cast(Any, value)))
    if hasattr(value, "to_dict"):
        return _plain(value.to_dict())
    if hasattr(value, "model_dump"):
        return _plain(value.model_dump())
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_plain(item) for item in value]
    return str(value)


class ValidationService:
    REQUIRED_FACT_KEYS = {
        "schema_version",
        "review_date",
        "market",
        "ranking",
        "selected_sectors",
        "technicals",
        "news",
        "data_quality",
        "provenance",
    }
    _SENSITIVE_PATTERN = re.compile(
        r"(?i)(?:api[_ -]?key|password|passwd|authorization|cookie|access[_ -]?token|secret)\s*[:=]\s*\S+"
    )
    _CAUSAL_PATTERN = re.compile(
        r"(?:由于|因(?:此|为)|导致|driven by|because of|caused by)", re.IGNORECASE
    )
    _DECIMAL_PATTERN = re.compile(r"(?:-[\d,]+\.\d+|(?<![0-9A-Za-z_.])[\d,]+\.\d+)")
    _AMOUNT_UNIT_PATTERN = re.compile(r"(?<![0-9A-Za-z_.])(-?[\d,]+\.\d+)(\u4e07\u4ebf\u5143|\u4ebf\u5143|\u4e07\u5143)")
    _URL_PATTERN = re.compile(r"https?://[^\s<>()\]]+")

    def validate_facts(self, facts: FactsSnapshot | Mapping[str, Any]) -> ValidationReport:
        issues: list[ValidationIssue] = []
        raw = _plain(facts.to_dict() if isinstance(facts, FactsSnapshot) else facts)
        if not isinstance(raw, Mapping):
            return ValidationReport(
                "facts",
                (ValidationIssue("facts_not_mapping", "error", "Facts must be a mapping."),),
            )
        payload = dict(raw)
        supplied = str(payload.pop("facts_version", "") or "")
        missing = self.REQUIRED_FACT_KEYS - set(payload)
        for key in sorted(missing):
            issues.append(
                ValidationIssue(
                    "missing_required_key", "error", f"Missing required facts field: {key}", key
                )
            )
        if not payload.get("review_date"):
            issues.append(
                ValidationIssue(
                    "missing_review_date", "error", "review_date is required", "review_date"
                )
            )
        else:
            try:
                review_day = date.fromisoformat(str(payload["review_date"])[:10])
            except ValueError:
                review_day = None
                issues.append(
                    ValidationIssue(
                        "invalid_review_date",
                        "error",
                        "review_date must be ISO date",
                        "review_date",
                    )
                )
        computed = facts_version(payload)
        if supplied and supplied != computed:
            issues.append(
                ValidationIssue(
                    "facts_version_mismatch",
                    "error",
                    "facts_version does not match facts content",
                    "facts_version",
                )
            )
        ranking = payload.get("ranking")
        if not isinstance(ranking, Mapping):
            issues.append(
                ValidationIssue("invalid_ranking", "error", "ranking must be a mapping", "ranking")
            )
        else:
            for key in ("full_ranking", "top_gainers", "top_losers"):
                if key not in ranking:
                    issues.append(
                        ValidationIssue(
                            "missing_ranking_field",
                            "error",
                            f"ranking.{key} is required",
                            f"ranking.{key}",
                        )
                    )
        for index, item in enumerate(
            payload.get("news", []) if isinstance(payload.get("news"), list) else []
        ):
            if not isinstance(item, Mapping):
                issues.append(
                    ValidationIssue(
                        "invalid_news_item",
                        "error",
                        "News item must be a mapping",
                        f"news[{index}]",
                    )
                )
                continue
            for key in ("title", "source", "published_at", "url"):
                if not item.get(key):
                    issues.append(
                        ValidationIssue(
                            "missing_news_attribution",
                            "error",
                            f"News item lacks {key}",
                            f"news[{index}].{key}",
                        )
                    )
            parsed = urlparse(str(item.get("url") or ""))
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                issues.append(
                    ValidationIssue(
                        "invalid_news_url",
                        "error",
                        "News URL must be absolute HTTP(S)",
                        f"news[{index}].url",
                    )
                )
            if "review_day" in locals() and review_day and item.get("published_at"):
                try:
                    published = datetime.fromisoformat(
                        str(item["published_at"]).replace("Z", "+00:00")
                    ).date()
                    if published > review_day:
                        issues.append(
                            ValidationIssue(
                                "future_news",
                                "error",
                                "News is after the review date",
                                f"news[{index}].published_at",
                            )
                        )
                except ValueError:
                    issues.append(
                        ValidationIssue(
                            "invalid_news_time",
                            "error",
                            "News timestamp must be ISO",
                            f"news[{index}].published_at",
                        )
                    )
        if self._SENSITIVE_PATTERN.search(canonical_json(payload)):
            issues.append(
                ValidationIssue(
                    "sensitive_content",
                    "error",
                    "Facts must not include credentials or authentication data",
                )
            )
        return ValidationReport("facts", tuple(issues))

    def validate_report(
        self, report: Any, facts: FactsSnapshot | Mapping[str, Any]
    ) -> ValidationReport:
        issues: list[ValidationIssue] = []
        snapshot = FactSnapshotService().ensure(facts)
        report_map = _plain(report.to_dict() if hasattr(report, "to_dict") else report)
        if not isinstance(report_map, Mapping):
            return ValidationReport(
                "report",
                (
                    ValidationIssue(
                        "report_not_mapping",
                        "error",
                        "Report must be a mapping or GeneratedReport.",
                    ),
                ),
            )
        text = str(
            report_map.get("markdown") or report_map.get("body") or report_map.get("html") or ""
        )
        if not text.strip():
            issues.append(
                ValidationIssue("empty_report", "error", "Report text is empty", "markdown")
            )
        if str(report_map.get("facts_version") or "") != snapshot.facts_version:
            issues.append(
                ValidationIssue(
                    "report_facts_version_mismatch",
                    "error",
                    "Report does not reference the supplied facts snapshot",
                    "facts_version",
                )
            )
        if self._SENSITIVE_PATTERN.search(text):
            issues.append(
                ValidationIssue(
                    "sensitive_content", "error", "Report contains credential-like text"
                )
            )
        if "reasoning_content" in text:
            issues.append(
                ValidationIssue(
                    "reasoning_content_leak", "error", "Reasoning content must not be published"
                )
            )
        if self._CAUSAL_PATTERN.search(text):
            issues.append(
                ValidationIssue(
                    "unattributed_causal_claim",
                    "warning",
                    "Causal wording requires explicit, verified evidence",
                )
            )
        fact_decimals = self._decimal_values(snapshot.payload)
        fact_decimals.update(self._news_decimal_values(snapshot.payload))
        amount_scales = {
            match.group(1): {
                "\u4e07\u4ebf\u5143": Decimal("1000000000000"),
                "\u4ebf\u5143": Decimal("100000000"),
                "\u4e07\u5143": Decimal("10000"),
            }[match.group(2)]
            for match in self._AMOUNT_UNIT_PATTERN.finditer(text)
        }
        scaled_fact_values = {
            scale: {value / scale for value in fact_decimals}
            for scale in set(amount_scales.values())
        }
        for literal in set(self._DECIMAL_PATTERN.findall(text)):
            try:
                numeric = Decimal(literal.replace(",", "")).normalize()
            except Exception:
                continue
            scaled_amount = amount_scales.get(literal)
            is_fact_display = self._matches_fact_display(numeric, fact_decimals)
            if scaled_amount is not None:
                # The report displays a scaled amount (for example 168.22亿元).
                # Validate precision in that displayed unit instead of multiplying the
                # literal back to yuan, which would incorrectly retain a 0.01-yuan
                # tolerance rather than the intended 0.01亿元 tolerance.
                is_fact_display = is_fact_display or self._matches_fact_display(
                    numeric, scaled_fact_values[scaled_amount]
                )
            if not is_fact_display:
                issues.append(
                    ValidationIssue(
                        "number_not_in_facts",
                        "error",
                        f"Decimal {literal} is not present in facts",
                        "markdown",
                    )
                )
        source_urls = {
            str(item.get("url"))
            for item in snapshot.payload.get("news", [])
            if isinstance(item, Mapping) and item.get("url")
        }
        for url in self._URL_PATTERN.findall(text):
            if url.rstrip(".,。") not in source_urls:
                issues.append(
                    ValidationIssue(
                        "unapproved_source_url",
                        "warning",
                        "Report URL is not in the news snapshot",
                        "markdown",
                    )
                )
        return ValidationReport("report", tuple(issues))

    @staticmethod
    def _decimal_values(value: Any) -> set[Decimal]:
        """Compare numeric values rather than display precision (10.5 == 10.50)."""
        output: set[Decimal] = set()

        def walk(item: Any) -> None:
            if isinstance(item, bool) or item is None:
                return
            if isinstance(item, (int, float, Decimal)):
                try:
                    output.add(Decimal(str(item)).normalize())
                except Exception:
                    pass
                return
            if isinstance(item, Mapping):
                for child in item.values():
                    walk(child)
                return
            if isinstance(item, (list, tuple, set)):
                for child in item:
                    walk(child)

        walk(value)
        return output

    @classmethod
    def _news_decimal_values(cls, payload: Mapping[str, Any]) -> set[Decimal]:
        """Allow decimal literals that are part of captured, attributed news text.

        Market/report validation intentionally rejects free-floating invented
        numbers.  News titles and feed-supplied summaries are already part of the
        immutable facts snapshot, however, and the report is expected to quote
        those titles verbatim in the news mapping/source sections.  Extract only
        decimal literals from those attributed news fields, not from arbitrary
        provenance blobs, so a cited headline such as ``18.7%`` validates while
        an uncited report-only number still fails.
        """

        output: set[Decimal] = set()
        news = payload.get("news", [])
        if not isinstance(news, list):
            return output
        for item in news:
            if not isinstance(item, Mapping):
                continue
            for key in ("title", "summary"):
                text = str(item.get(key) or "")
                for literal in cls._DECIMAL_PATTERN.findall(text):
                    try:
                        output.add(Decimal(literal.replace(",", "")).normalize())
                    except Exception:
                        continue
        return output

    @staticmethod
    def _matches_fact_display(literal: Decimal, facts: set[Decimal]) -> bool:
        """Accept a report value only when it is an exact fact or its display rounding.

        Reports intentionally present prices and percentages at a readable fixed
        precision (for example, a fact of ``362.2648`` becomes ``362.26``).  The
        prior equality-only comparison incorrectly rejected that deterministic,
        source-preserving display.  We compare at the literal's own precision;
        arbitrary values still fail unless a fact rounds to exactly that text.
        """
        if literal in facts:
            return True
        exponent = literal.as_tuple().exponent
        if not isinstance(exponent, int):
            return False
        quantum = Decimal(1).scaleb(exponent)
        half = quantum / 2
        try:
            for value in facts:
                # Accept the literal as a legitimate fixed-precision display of a fact
                # when it is that fact's rounding, OR when the fact sits within half a
                # display unit of the literal.  The tolerance closes the half-way gap
                # where float-based report formatting and Decimal half-even rounding
                # disagree (a fact ``3734.525`` shown as ``3734.53``).  An invented
                # number has no fact that close and still fails.
                if (
                    value.quantize(quantum) == literal
                    or abs(value - literal) <= half
                    # Report prose commonly writes a fall as "跌4.27%", while
                    # the corresponding fact stores the signed value -4.26779.
                    # The sign is carried by the adjacent Chinese direction word;
                    # accept the absolute display value without weakening the
                    # requirement that a fact exists at the shown precision.
                    or abs(value).quantize(quantum) == abs(literal)
                    or abs(abs(value) - abs(literal)) <= half
                ):
                    return True
            return False
        except Exception:
            return False

    validate = validate_facts


LocalFactsValidator = ValidationService


def validate_facts(facts: FactsSnapshot | Mapping[str, Any]) -> ValidationReport:
    return ValidationService().validate_facts(facts)
