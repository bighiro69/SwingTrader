"""Reproducible stock-analysis and opportunity-ranking pipeline."""

from swing_trader.analysis.models import (
    AnalysisScanResult,
    CandidateAnalysis,
    CandidateStatus,
    CompanyIdentifier,
    CoverageProvenance,
    DataFreshness,
    ScanStatus,
)
from swing_trader.analysis.market_regime import (
    BreadthObservation,
    IndexMarketCondition,
    MarketRegimeAssessment,
    MarketRegimeEngine,
    MarketRegimePolicy,
    Regime,
    VIXObservation,
)

__all__ = [
    "AnalysisScanResult",
    "CandidateAnalysis",
    "CandidateStatus",
    "CompanyIdentifier",
    "CoverageProvenance",
    "DataFreshness",
    "ScanStatus",
    "BreadthObservation",
    "IndexMarketCondition",
    "MarketRegimeAssessment",
    "MarketRegimeEngine",
    "MarketRegimePolicy",
    "Regime",
    "VIXObservation",
    "StockAnalysisPipeline",
]


def __getattr__(name: str):
    if name != "StockAnalysisPipeline":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from swing_trader.analysis.pipeline import StockAnalysisPipeline

    globals()[name] = StockAnalysisPipeline
    return StockAnalysisPipeline
