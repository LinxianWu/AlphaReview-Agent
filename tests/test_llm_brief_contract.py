"""Focused contract tests for the attributable investment-manager brief."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from market_review.app.config import Settings
from market_review.app.exceptions import DeepSeekSchemaError
from market_review.app.providers.llm import (
    DeepSeekClient,
    MockLlmProvider,
    extract_investment_manager_brief,
)

PARAGRAPH = (
    "Market breadth remained selective as participants assessed earnings resilience, policy delivery, liquidity, "
    "and the consistency between price action and the available fact set. Stronger areas require follow-up on "
    "turnover and breadth before a single-session move can be described as a durable trend. Weaker areas should "
    "be reviewed alongside valuation, technical positioning, and the timing of attributable news rather than "
    "being treated as a direct verdict on operating conditions. "
    "\n\n"
    "The review links major-index moves, sector rankings, technical observations, and captured news metadata in "
    "one auditable framework. Where timing, coverage, or relevance is incomplete, the item remains a question "
    "for verification instead of becoming an invented number, ranking, or causal explanation. The next session "
    "should be monitored for confirmation through turnover, breadth, leadership persistence, stabilization, "
    "rotation, or additional risk release. "
    "\n\n"
    "This test text contains no real market data or investment advice. It exists only to exercise the 600-1000 "
    "character contract and preservation of blank-line paragraph boundaries. A production report must continue "
    "to rely on validated structured facts, source links, and human review; model wording cannot replace data "
    "validation, compliance review, or an investment decision."
)[:900]


NORMALIZED_PARAGRAPH = "\n\n".join(" ".join(block.split()) for block in PARAGRAPH.split("\n\n"))


def _facts(*urls: str) -> dict[str, Any]:
    return {"news": [{"url": url} for url in urls]}


def test_extract_investment_manager_brief_normalizes_and_keeps_only_safe_fields() -> None:
    first_url = "https://official.example/news/first"
    second_url = "https://official.example/news/second"
    messy_paragraph = "  " + PARAGRAPH.replace("Market breadth", "Market\n  breadth", 1) + "  "
    parsed = {
        "unexpected_root_field": "discarded",
        "investment_manager_brief": {
            "paragraph": messy_paragraph,
            "source_urls": [second_url, first_url],
            "unexpected_brief_field": "discarded",
        },
    }
    brief = extract_investment_manager_brief(parsed, _facts(first_url, second_url))
    assert brief == {"paragraph": NORMALIZED_PARAGRAPH, "source_urls": [second_url, first_url]}
    assert brief["paragraph"].count("\n\n") >= 1


@pytest.mark.parametrize(
    ("brief", "facts", "error"),
    [
        ({"paragraph": f"{PARAGRAPH} See https://official.example/news/first.", "source_urls": ["https://official.example/news/first"]}, _facts("https://official.example/news/first"), "must not embed URLs"),
        ({"paragraph": "too short", "source_urls": []}, _facts(), "800-1800 characters"),
        ({"paragraph": "x" * 1801, "source_urls": []}, _facts(), "800-1800 characters"),
    ],
)
def test_extract_investment_manager_brief_rejects_unattributable_content(brief: dict[str, Any], facts: dict[str, Any], error: str) -> None:
    with pytest.raises(DeepSeekSchemaError, match=error):
        extract_investment_manager_brief({"investment_manager_brief": brief}, facts)


def test_extract_investment_manager_brief_sanitizes_or_backfills_model_citations() -> None:
    source_url = "https://official.example/news/first"
    second_url = "https://official.example/news/second"
    no_citation = extract_investment_manager_brief(
        {"investment_manager_brief": {"paragraph": PARAGRAPH, "source_urls": []}},
        _facts(source_url, second_url),
    )
    invalid_citation = extract_investment_manager_brief(
        {"investment_manager_brief": {"paragraph": PARAGRAPH, "source_urls": ["https://untrusted.example/news"]}},
        _facts(source_url, second_url),
    )
    assert no_citation["source_urls"] == [source_url, second_url]
    assert invalid_citation["source_urls"] == [source_url, second_url]


def test_mock_llm_provider_returns_contract_for_captured_and_empty_news() -> None:
    news_url = "https://official.example/news/first"
    provider = MockLlmProvider()
    with_news = provider.generate_report(_facts(news_url), "short draft", require_json=True)
    without_news = provider.generate_report(_facts(), "short draft", require_json=True)
    assert with_news.parsed_json is not None
    assert without_news.parsed_json is not None
    assert extract_investment_manager_brief(with_news.parsed_json, _facts(news_url))["source_urls"] == [news_url]
    assert extract_investment_manager_brief(without_news.parsed_json, _facts())["source_urls"] == []


class _RecordingCompletions:
    def __init__(self, content: str) -> None:
        self.content = content
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self.content))], usage={})


def test_deepseek_client_requests_and_sanitizes_manager_brief_json() -> None:
    source_url = "https://official.example/news/first"
    completions = _RecordingCompletions(json.dumps({"untrusted": "discarded", "investment_manager_brief": {"paragraph": f" {PARAGRAPH}  ", "source_urls": [source_url], "extra": "discarded"}}))
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    provider = DeepSeekClient(Settings(
        mock_mode=False,
        deepseek_api_key="unit-test-key",
        deepseek_max_retries=0,
        deepseek_report_thinking=False,
        deepseek_report_max_tokens=3000,
    ), client=client)
    response = provider.generate_report(_facts(source_url), "deterministic draft", require_json=True)
    system_prompt = completions.calls[0]["messages"][0]["content"]
    assert "investment_manager_brief" in system_prompt
    assert "source_urls" in system_prompt
    assert "at most 8" in system_prompt
    assert "800-1800" in system_prompt
    assert "3-6 natural paragraphs" in system_prompt
    assert completions.calls[0]["max_tokens"] == 3000
    assert completions.calls[0]["extra_body"]["thinking"]["type"] == "disabled"
    assert response.parsed_json is not None
    rendered_brief = response.parsed_json["investment_manager_brief"]["paragraph"]
    assert "600" not in rendered_brief and "1000" not in rendered_brief
    assert "\n\n" in rendered_brief
    assert response.parsed_json["investment_manager_brief"]["source_urls"] == [source_url]
    assert json.loads(response.content) == response.parsed_json




def test_deepseek_client_omits_max_tokens_when_debug_cap_is_zero() -> None:
    source_url = "https://official.example/news/first"
    completions = _RecordingCompletions(
        json.dumps({"investment_manager_brief": {"paragraph": PARAGRAPH, "source_urls": [source_url]}})
    )
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    provider = DeepSeekClient(
        Settings(
            mock_mode=False,
            deepseek_api_key="unit-test-key",
            deepseek_max_retries=0,
            deepseek_report_max_tokens=0,
        ),
        client=client,
    )
    provider.generate_report(_facts(source_url), "deterministic draft", require_json=True)
    assert "max_tokens" not in completions.calls[0]

@pytest.mark.parametrize(
    "content",
    [
        "```json\n" + json.dumps({"investment_manager_brief": {"paragraph": PARAGRAPH, "source_urls": []}}) + "\n```",
        "Model preface: " + json.dumps({"investment_manager_brief": {"paragraph": PARAGRAPH, "source_urls": []}}),
    ],
)
def test_deepseek_client_accepts_fenced_or_prefixed_json_object(content: str) -> None:
    source_url = "https://official.example/news/first"
    completions = _RecordingCompletions(content)
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    provider = DeepSeekClient(
        Settings(mock_mode=False, deepseek_api_key="unit-test-key", deepseek_max_retries=0),
        client=client,
    )
    response = provider.generate_report(_facts(source_url), "deterministic draft", require_json=True)
    assert response.parsed_json is not None
    assert response.parsed_json["investment_manager_brief"]["source_urls"] == [source_url]

