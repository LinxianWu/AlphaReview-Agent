"""Provider factories keep application services independent of vendor SDK imports."""

from __future__ import annotations

from ..config import Settings
from .ifind_sdk import IFindClient
from .llm import DeepSeekClient, MockLlmProvider, build_llm_provider
from .mock import MockProvider


def build_market_data_provider(settings: Settings) -> MockProvider | IFindClient:
    """Choose a provider explicitly from mode; a real failure never falls back to mock data."""
    return MockProvider() if settings.mock_mode else IFindClient(settings)


__all__ = [
    "DeepSeekClient",
    "IFindClient",
    "MockLlmProvider",
    "MockProvider",
    "build_llm_provider",
    "build_market_data_provider",
]
