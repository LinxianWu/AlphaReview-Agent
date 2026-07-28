"""Domain exceptions with messages safe to surface in job status and logs."""

from __future__ import annotations


class MarketReviewError(RuntimeError):
    """Base exception for expected application failures."""


class ConfigurationError(MarketReviewError):
    """Raised for unsafe or incomplete runtime configuration."""


class ProviderError(MarketReviewError):
    """Base exception for external-provider failures."""


class IFindSdkUnavailableError(ProviderError):
    pass


class IFindLoginError(ProviderError):
    pass


class IFindDuplicateLoginError(IFindLoginError):
    pass


class IFindPermissionError(ProviderError):
    pass


class IFindRequestError(ProviderError):
    pass


class IFindEmptyDataError(ProviderError):
    pass


class IFindDataNormalizationError(ProviderError):
    pass


class DataValidationError(MarketReviewError):
    pass


class SectorUniverseError(MarketReviewError):
    pass


class SectorRankingError(MarketReviewError):
    pass


class ChartGenerationError(MarketReviewError):
    pass


class NewsProviderError(ProviderError):
    pass


class DeepSeekAuthenticationError(ProviderError):
    pass


class DeepSeekRateLimitError(ProviderError):
    pass


class DeepSeekResponseError(ProviderError):
    pass


class DeepSeekSchemaError(ProviderError):
    pass


class ReportGenerationError(MarketReviewError):
    pass


class ReportValidationError(MarketReviewError):
    pass


class DocumentExportError(MarketReviewError):
    pass
