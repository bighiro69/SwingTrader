"""Trend, relative-strength, VCP, and technical scoring engines."""

from swing_trader.signals.models import (
    MarketConditionsResult,
    RelativeStrengthResult,
    ScoreComponent,
    TechnicalScore,
    TrendCondition,
    TrendTemplateResult,
    VCPContraction,
    VCPMeasurement,
    VCPResult,
    VCPStatus,
)
from swing_trader.signals.relative_strength import RelativeStrengthEngine
from swing_trader.signals.scoring import (
    EntrySetupEvaluator,
    MarketConditionsEvaluator,
    TechnicalScoreCalculator,
)
from swing_trader.signals.trend_template import TrendTemplateEvaluator
from swing_trader.signals.vcp import VCPAnalyzer, VCPConfiguration

__all__ = [
    "EntrySetupEvaluator",
    "MarketConditionsEvaluator",
    "MarketConditionsResult",
    "RelativeStrengthEngine",
    "RelativeStrengthResult",
    "ScoreComponent",
    "TechnicalScore",
    "TechnicalScoreCalculator",
    "TrendCondition",
    "TrendTemplateEvaluator",
    "TrendTemplateResult",
    "VCPAnalyzer",
    "VCPConfiguration",
    "VCPContraction",
    "VCPMeasurement",
    "VCPResult",
    "VCPStatus",
]
