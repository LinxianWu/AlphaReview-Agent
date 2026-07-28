"""DeepSeek-compatible LLM adapter and deterministic no-network mock."""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Mapping
from typing import Any

from ..config import Settings
from ..exceptions import (
    DeepSeekAuthenticationError,
    DeepSeekRateLimitError,
    DeepSeekResponseError,
    DeepSeekSchemaError,
)
from ..logging_config import redact_sensitive_data
from ..schemas import LlmResponse

logger = logging.getLogger("market_review.llm")

__all__ = [
    "DeepSeekClient",
    "MockLlmProvider",
    "build_llm_provider",
    "extract_investment_manager_brief",
]

_BRIEF_MIN_CHARS = 800
_BRIEF_MAX_CHARS = 1800
_BRIEF_MODEL_MAX_CHARS = 3000
_BRIEF_MAX_SOURCE_URLS = 8
_WHITESPACE = re.compile(r"\s+")
_EMBEDDED_URL = re.compile(r"https?://\S+", re.IGNORECASE)
# The model-assisted narrative is qualitative. Exact figures are rendered by the
# deterministic fact-backed sections, where every number has a source and a fixed
# two-decimal display rule. This guard prevents a fluent model from introducing
# abbreviated or rounded values such as ``179.5k`` into published narrative text.
_MODEL_NUMERIC_LITERAL = re.compile(
    r"(?<![0-9A-Za-z_.])[-+]?\d[\d,]*(?:\.\d+)?(?:[%\uFF05]|[kKmMbB])?(?![0-9A-Za-z_.])"
)


def _neutralize_model_numeric_literals(text: str) -> str:
    """Remove Arabic-number literals from model prose without altering fact tables."""

    return _MODEL_NUMERIC_LITERAL.sub("相应", text)


def _captured_news_urls(facts: Mapping[str, Any]) -> tuple[str, ...]:
    """Return fact-backed news URLs in their original, deterministic order."""

    news = facts.get("news", [])
    if news is None:
        news = []
    if not isinstance(news, list):
        raise DeepSeekSchemaError("facts.news must be a list when supplied")

    urls: list[str] = []
    seen: set[str] = set()
    for position, item in enumerate(news, start=1):
        if not isinstance(item, Mapping):
            raise DeepSeekSchemaError(f"facts.news item {position} must be an object")
        value = item.get("url")
        if not isinstance(value, str) or not value.strip():
            raise DeepSeekSchemaError(f"facts.news item {position} must contain a URL")
        url = value.strip()
        if url not in seen:
            seen.add(url)
            urls.append(url)
    return tuple(urls)


def extract_investment_manager_brief(
    parsed: Mapping[str, Any],
    facts: Mapping[str, Any],
    *,
    max_chars: int = _BRIEF_MAX_CHARS,
    neutralize_numeric_literals: bool = False,
) -> dict[str, Any]:
    """Validate and reduce a model response to its attributable manager brief.

    The returned value intentionally contains only the normalized paragraph and
    source URLs.  This prevents unrequested model fields from entering the
    persisted report payload and makes each cited source traceable to facts.
    """

    if not isinstance(parsed, Mapping):
        raise DeepSeekSchemaError("DeepSeek JSON response must be an object")
    if not isinstance(facts, Mapping):
        raise DeepSeekSchemaError("facts_json must be a structured mapping")

    raw_brief = parsed.get("investment_manager_brief")
    if not isinstance(raw_brief, Mapping):
        raise DeepSeekSchemaError("investment_manager_brief must be an object")

    raw_paragraph = raw_brief.get("paragraph")
    if not isinstance(raw_paragraph, str):
        raise DeepSeekSchemaError("investment_manager_brief.paragraph must be a string")
    # Collapse whitespace *within* each paragraph but preserve blank-line paragraph
    # breaks, so a longer (800+ character) review reads as a few natural paragraphs
    # rather than one dense block.
    blocks = [_WHITESPACE.sub(" ", block).strip() for block in re.split(r"\n\s*\n", raw_paragraph)]
    paragraph = "\n\n".join(block for block in blocks if block)
    # Exact figures belong to deterministic tables and technical sections. Real
    # provider output is normalised to qualitative prose, preventing a malformed
    # abbreviation or non-standard rounding from bypassing fact validation. The
    # default remains lossless for mock/provider-contract callers.
    if neutralize_numeric_literals:
        paragraph = _neutralize_model_numeric_literals(paragraph)
    if not paragraph:
        raise DeepSeekSchemaError("investment_manager_brief.paragraph must be non-empty")
    if _EMBEDDED_URL.search(paragraph):
        raise DeepSeekSchemaError("investment_manager_brief.paragraph must not embed URLs")
    if not _BRIEF_MIN_CHARS <= len(paragraph) <= max_chars:
        raise DeepSeekSchemaError(
            "investment_manager_brief.paragraph must contain "
            f"{_BRIEF_MIN_CHARS}-{max_chars} characters; received {len(paragraph)}"
        )

    # URLs never originate from a model-owned data source.  Accept only valid,
    # de-duplicated URLs already present in the immutable news snapshot.  If the
    # model omits or formats citations incorrectly, attach a small deterministic
    # subset of the captured sources rather than discarding an otherwise valid
    # 800-1800 character research brief.
    raw_source_urls = raw_brief.get("source_urls", [])
    captured_urls = _captured_news_urls(facts)
    allowed_urls = set(captured_urls)
    candidates = raw_source_urls if isinstance(raw_source_urls, list) else []
    source_urls: list[str] = []
    for value in candidates:
        if not isinstance(value, str):
            continue
        url = value.strip()
        if (
            url
            and not any(character.isspace() for character in url)
            and url in allowed_urls
            and url not in source_urls
        ):
            source_urls.append(url)
        if len(source_urls) >= _BRIEF_MAX_SOURCE_URLS:
            break
    if not source_urls and captured_urls:
        source_urls = list(captured_urls[:2])

    return {"paragraph": paragraph, "source_urls": source_urls}


def _mock_investment_manager_brief(facts_json: Mapping[str, Any]) -> dict[str, Any]:
    """Build a deterministic contract-conforming brief without network access."""

    captured_urls = _captured_news_urls(facts_json)
    paragraphs = (
        "本段为本地 Mock 模式生成的演示性复盘文字，用于检查报告排版、字段约束和多段落呈现是否正常。Mock 模式不连接 iFinD、新闻源或 DeepSeek 服务，不读取真实行情，也不会形成对指数、行业、个股、资金流向或投资决策的判断。因此，本段中的说明不能替代真实复盘，更不能作为交易、配置或风控依据。系统在这一模式下仍会生成结构化事实快照、指标表格、技术观察和导出文件，目的仅是让使用者在零 API 成本的条件下核验流程能否完整跑通。正式使用时，应先确认交易日、数据权限、数据完整性与新闻来源，再由研究人员结合原始数据进行人工复核。",
        "在真实运行流程中，程序会先固化收盘后的指数表现、行业或概念排序、技术指标和已采集新闻元数据，再将经过压缩的事实子集交给语言模型进行文字归纳。模型只能总结已提供的信息，不能补造数字、排名、事件细节或因果结论；如引用新闻链接，也只能从已采集的链接列表中选择。若输入缺失、数据延迟、模型返回不合规，或当天预算保护已触发，系统会保留确定性报告并标注相应状态，交由人工进一步确认。上线发布前，还应检查模型可用性、费用参数、每日预算阈值及数据授权范围，确保报告过程可追溯、可复核且符合内部使用要求。",        "使用 Mock 验收时，重点应检查生成文件是否齐全、中文标题和表格是否可读、DeepSeek 研判是否保留空行分段，以及 validation.json 是否显示通过。真实日报则应在收盘后运行，并在发布前结合当日原始行情、新闻全文和组合约束进行二次确认。该工具提供的是可审计的研究工作流，不替代投委会判断、风险控制流程或任何人工审批环节。",
    )
    paragraph = "\n\n".join(paragraphs)
    if len(paragraph) < _BRIEF_MIN_CHARS:
        paragraph += (
            "\n\n本地 Mock 文本还会额外提示：真实运行时应核对隔夜海外市场的已收盘日期、"
            "A股当日行情的收盘状态、图表中的技术位标注以及导出文档是否完整。"
            "这些检查用于验证系统流程，不代表任何真实市场观点或投资建议。"
            "验收人员还应确认中文字符、图表标题、段落间距和文件下载链接均可正常显示。"
        )
    return {"paragraph": paragraph, "source_urls": list(captured_urls[:1])}


class MockLlmProvider:
    """Deterministic local report polisher; it never instantiates an HTTP client."""

    is_mock = True

    def generate_report(
        self,
        facts_json: dict[str, Any],
        deterministic_draft: str,
        *,
        model: str | None = None,
        require_json: bool = True,
    ) -> LlmResponse:
        if not isinstance(facts_json, Mapping):
            raise DeepSeekSchemaError("facts_json must be a structured mapping")
        brief = _mock_investment_manager_brief(facts_json)
        payload = {
            "investment_manager_brief": extract_investment_manager_brief(
                {"investment_manager_brief": brief}, facts_json
            )
        }
        content = json.dumps(payload, ensure_ascii=False) if require_json else deterministic_draft
        return LlmResponse(
            content=content,
            model=model or "mock-deepseek",
            parsed_json=payload if require_json else None,
            usage={},
            provider="mock",
            is_mock=True,
        )

    def health_check(self) -> dict[str, Any]:
        return {"provider": "mock", "available": True, "mock_mode": True, "network_calls": 0}


class DeepSeekClient:
    """Minimal OpenAI-compatible adapter with documented DeepSeek thinking controls."""

    is_mock = False

    def __init__(self, settings: Settings, *, client: Any | None = None) -> None:
        self.settings = settings
        self._client = client

    def _client_or_raise(self) -> Any:
        if not self.settings.deepseek_api_key:
            raise DeepSeekAuthenticationError("DEEPSEEK_API_KEY is not configured")
        if self._client is not None:
            return self._client
        try:
            from openai import OpenAI
        except ImportError as exc:
            raise DeepSeekResponseError(
                "OpenAI-compatible client dependency is unavailable"
            ) from exc
        self._client = OpenAI(
            base_url=self.settings.deepseek_base_url,
            api_key=self.settings.deepseek_api_key.get_secret_value(),
            timeout=self.settings.deepseek_timeout_seconds,
            max_retries=0,
        )
        return self._client

    def generate_report(
        self,
        facts_json: dict[str, Any],
        deterministic_draft: str,
        *,
        model: str | None = None,
        require_json: bool = True,
    ) -> LlmResponse:
        if not isinstance(facts_json, Mapping):
            raise DeepSeekSchemaError("facts_json must be a structured mapping")
        client = self._client_or_raise()
        selected_model = model or self.settings.deepseek_model_report
        output_contract = (
            "Return exactly one JSON object and no Markdown. Its exact shape is: "
            "{\"investment_manager_brief\": {\"paragraph\": \"...\", \"source_urls\": [\"...\"]}}. "
            "Write paragraph primarily in Simplified Chinese. The production target is 1600-2400 Chinese characters; "
            "when the supplied facts are sufficient, do not stop at 800-1200 characters and allow a complete review up "
            "to 3000 characters. The standalone legacy validator still accepts 800-1800 characters only for backward "
            "compatibility. Before returning, check that the response normally reaches at least 1600 characters. Do not "
            "use the shorter legacy 3-6 natural paragraphs target; use 5-8 natural paragraphs separated by blank lines, "
            "preferably 6-7 when the available facts are sufficient. Open the first paragraph with a distinct investment-manager "
            "stance: state the portfolio posture, preferred exposure and what would invalidate that stance before expanding the evidence. "
            "Use the voice of an investment manager preparing for an investment committee: conclusion first, then allocation trade-offs, "
            "execution discipline and risk boundary. Do not use generic news-summary phrasing, slogans, certainty beyond the facts, or "
            "personalized investment instructions. The narrative must read like a research note rather than a list of observations. "
            "In order, cover: (1) major-index, turnover and breadth characteristics, "
            "(2) leading/lagging structure and the difference between theme strength and market-wide confirmation, "
            "(3) technical positioning with explicit support/resistance and moving-average interpretation, "
            "(4) captured domestic policy/industry/news catalysts and what remains unverified, (5) the latest completed "
            "overseas session and cross-market implications when overseas facts exist, explicitly stating data limits "
            "when they do not, (6) portfolio exposure, risk budget, scenario conditions and next-session watch items. "
            "Distinguish facts, interpretation and conditions; do not invent numbers, rankings, causes, or facts. "
            "The model-assisted paragraph must not use any Arabic numerals, percentage signs, or k/m/b-style abbreviations: "
            "all exact figures are shown separately in deterministic fact tables with two decimal places. "
            "Do not embed URLs in paragraph. source_urls "
            "must be a JSON array of "
            "at most 8 unique bare URLs copied only from facts.news[].url; use [] if no captured news is relevant. "
            "Do not add any other keys or a JSON code fence."
            if require_json
            else (
                "Write a 1600-2400 character daily investment-manager market review, primarily in Simplified Chinese, "
                "using 5-8 natural paragraphs, preferably 6-7, and only the supplied facts. Separate facts, interpretation, "
                "technical conditions, risks, portfolio scenarios and next-session watch items. Do not invent numbers or causal claims."
            )
        )
        messages = [
            {
                "role": "system",
                "content": (
                    "Use only the supplied structured facts and deterministic draft. "
                    "Do not invent numbers, rankings, or causal claims. "
                    f"{output_contract}"
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "facts": facts_json,
                        "deterministic_draft": deterministic_draft,
                        "require_json": require_json,
                    },
                    ensure_ascii=False,
                ),
            },
        ]
        request_kwargs: dict[str, Any] = {
            "model": selected_model,
            "messages": messages,
            # DeepSeek's OpenAI-compatible API accepts this extension through
            # ``extra_body``.  It is deliberately a configuration value rather
            # than a prompt instruction, and neither it nor the response's
            # reasoning content is persisted or logged.
            "extra_body": {
                "thinking": {
                    "type": "enabled" if self.settings.deepseek_report_thinking else "disabled"
                }
            },
        }
        # A value of 0 intentionally omits max_tokens for debugging, leaving the
        # provider's default output limit in control. Production defaults remain capped.
        if self.settings.deepseek_report_max_tokens:
            request_kwargs["max_tokens"] = self.settings.deepseek_report_max_tokens
        if self.settings.deepseek_report_thinking:
            request_kwargs["reasoning_effort"] = self.settings.deepseek_reasoning_effort
        last_error: Exception | None = None
        for attempt in range(self.settings.deepseek_max_retries + 1):
            try:
                response = client.chat.completions.create(**request_kwargs)
                message = response.choices[0].message
                content = getattr(message, "content", None)
                if not content:
                    raise DeepSeekResponseError("DeepSeek response did not contain message content")
                parsed: dict[str, Any] | None = None
                if require_json:
                    brief = extract_investment_manager_brief(
                        self._parse_json(content),
                        facts_json,
                        max_chars=_BRIEF_MODEL_MAX_CHARS,
                        neutralize_numeric_literals=True,
                    )
                    parsed = {"investment_manager_brief": brief}
                    content = json.dumps(parsed, ensure_ascii=False)
                usage = self._usage(getattr(response, "usage", None))
                return LlmResponse(
                    content=content, model=selected_model, parsed_json=parsed, usage=usage
                )
            except Exception as exc:
                last_error = self._classify_error(exc)
                if (
                    not isinstance(last_error, DeepSeekRateLimitError)
                    or attempt >= self.settings.deepseek_max_retries
                ):
                    raise last_error from exc
                time.sleep(2**attempt)
        raise DeepSeekResponseError("DeepSeek request failed") from last_error

    @staticmethod
    def _parse_json(content: str) -> dict[str, Any]:
        """Extract one JSON object from compatible-model output without trusting prose."""

        normalized = content.strip().lstrip("\ufeff")
        fenced = re.fullmatch(
            r"```(?:json)?\s*(\{.*\})\s*```", normalized, re.DOTALL | re.IGNORECASE
        )
        candidates = [fenced.group(1) if fenced else normalized]
        if not fenced:
            first_brace = normalized.find("{")
            if first_brace > 0:
                candidates.append(normalized[first_brace:])
        decoder = json.JSONDecoder()
        for candidate in candidates:
            try:
                parsed, _ = decoder.raw_decode(candidate.lstrip())
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed
        raise DeepSeekSchemaError("DeepSeek response was not a JSON object")
    @staticmethod
    def _usage(usage: Any) -> dict[str, int | float]:
        if usage is None:
            return {}
        raw = (
            usage.model_dump()
            if hasattr(usage, "model_dump")
            else dict(usage)
            if isinstance(usage, Mapping)
            else {}
        )
        return {str(key): value for key, value in raw.items() if isinstance(value, (int, float))}

    @staticmethod
    def _classify_error(error: Exception) -> Exception:
        if isinstance(
            error,
            (
                DeepSeekAuthenticationError,
                DeepSeekRateLimitError,
                DeepSeekResponseError,
                DeepSeekSchemaError,
            ),
        ):
            return error
        status = getattr(error, "status_code", None)
        message = redact_sensitive_data(str(error))
        if status in {401, 403}:
            return DeepSeekAuthenticationError("DeepSeek authentication failed")
        if status == 429:
            return DeepSeekRateLimitError("DeepSeek rate limit reached")
        logger.warning(
            "deepseek_request_failed",
            extra={
                "error_type": type(error).__name__,
                "status": status,
                "provider_message": message,
            },
        )
        diagnostic = message[:240] or type(error).__name__
        return DeepSeekResponseError(f"DeepSeek request failed ({type(error).__name__}): {diagnostic}")

    def health_check(self) -> dict[str, Any]:
        return {
            "provider": "deepseek",
            "available": self.settings.deepseek_configured,
            "mock_mode": False,
            "message": "configuration-only health check; no network request was made",
        }


def build_llm_provider(settings: Settings) -> MockLlmProvider | DeepSeekClient:
    """Never silently select Mock when real-mode DeepSeek configuration is invalid."""
    return MockLlmProvider() if settings.mock_mode else DeepSeekClient(settings)



