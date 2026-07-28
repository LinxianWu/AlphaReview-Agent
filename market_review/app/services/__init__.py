"""Deterministic services used by the daily market-review workflow.

The package deliberately keeps the calculation layer independent from ORM and
HTTP-provider implementations.  Public services accept mappings, dataclasses,
Pydantic models, or Pandas data frames where practical so the collector and
web layers can evolve independently.
"""

from .charts import ChartRenderResult, ChartService
from .data_quality import DataQualityIssue, DataQualityReport, DataQualityService
from .documents import DocumentExportResult, DocumentExportService
from .facts import FactSnapshotService, FactsSnapshot
from .ifind_capability import (
    CapabilityResult,
    CapabilitySpec,
    IFindCapabilityReport,
    IFindCapabilityService,
)
from .news import NewsItem, NewsMatch, NewsService
from .ranking import RankingResult, RankingService, SectorRankingService
from .reporting import DeterministicReportService, GeneratedReport, ReportService
from .technical import TechnicalAnalysis, TechnicalAnalysisService
from .validation import LocalFactsValidator, ValidationIssue, ValidationReport, ValidationService

__all__ = [
    "AgentCheck",
    "ChartRenderResult",
    "ChartService",
    "DataQualityIssue",
    "DataQualityReport",
    "DataQualityService",
    "DeterministicReportService",
    "DocumentExportResult",
    "DocumentExportService",
    "FactSnapshotService",
    "FactsSnapshot",
    "GeneratedReport",
    "IFindCapabilityReport",
    "IFindCapabilityService",
    "CapabilityResult",
    "CapabilitySpec",
    "LocalFactsValidator",
    "NewsItem",
    "NewsMatch",
    "NewsService",
    "RankingResult",
    "RankingService",
    "ReportService",
    "ReviewAgent",
    "SectorRankingService",
    "TechnicalAnalysis",
    "TechnicalAnalysisService",
    "ValidationIssue",
    "ValidationReport",
    "ValidationService",
]

def __getattr__(name: str):
    """Load the Agent facade lazily to avoid a pipeline/services import cycle."""

    if name in {"AgentCheck", "ReviewAgent"}:
        from .review_agent import AgentCheck, ReviewAgent

        return {"AgentCheck": AgentCheck, "ReviewAgent": ReviewAgent}[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

