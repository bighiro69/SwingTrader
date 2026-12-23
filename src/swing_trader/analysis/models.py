from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Mapping

from swing_trader.data.historical_bars import DailyBar
from swing_trader.analysis.market_regime import MarketRegimeAssessment
from swing_trader.fundamentals.models import (
    CriterionStatus,
    FundamentalCriterionResult,
    FundamentalScreenResult,
)
from swing_trader.indicators.technical import IndicatorDataQuality
from swing_trader.signals.models import (
    RelativeStrengthResult,
    TechnicalScore,
    TrendTemplateResult,
    VCPResult,
)
from swing_trader.universe.models import (
    AlpacaAssetRecord,
    SecurityClassification,
    UniverseEligibility,
)


class ScanStatus(StrEnum):
    COMPLETE = "COMPLETE"
    PARTIAL = "PARTIAL"
    FAILURE = "FAILURE"


class CandidateStatus(StrEnum):
    QUALIFIED = "QUALIFIED"
    REJECTED = "REJECTED"
    INDETERMINATE = "INDETERMINATE"


@dataclass(frozen=True)
class CompanyIdentifier:
    symbol: str
    cik: str
    provider: str
    source_id: str
    available_at: datetime

    def __post_init__(self) -> None:
        if not self.symbol.strip():
            raise ValueError("company identifier symbol must not be empty")
        if len(self.cik) != 10 or not self.cik.isdigit():
            raise ValueError("company identifier CIK must contain 10 digits")
        if not self.provider.strip() or not self.source_id.strip():
            raise ValueError("company identifier must include provider and source_id")
        if self.available_at.tzinfo is None or self.available_at.utcoffset() is None:
            raise ValueError("company identifier available_at must be timezone-aware")


@dataclass(frozen=True)
class DataFreshness:
    status: CriterionStatus
    requested_session: date
    latest_candle_session: date | None
    provider_status: str | None
    issues: tuple[str, ...]
    missing_sessions: tuple[date, ...]
    unverified_leading_sessions: tuple[date, ...]
    unverified_trailing_sessions: tuple[date, ...]
    snapshot_quality: IndicatorDataQuality | None
    coverage_provenance: tuple[CoverageProvenance, ...] = ()


@dataclass(frozen=True)
class CoverageProvenance:
    requested_start: date
    requested_end: date
    status: str
    completeness_established: bool
    recorded_at: datetime
    provider: str | None
    issues: tuple[str, ...]
    coverage_notes: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.recorded_at.tzinfo is None or self.recorded_at.utcoffset() is None:
            raise ValueError("coverage recorded_at must be timezone-aware")


@dataclass(frozen=True)
class CandidateAnalysis:
    symbol: str
    name: str
    scanned_at: datetime
    cik: str | None
    company_identifier: CompanyIdentifier | None
    asset: AlpacaAssetRecord | None
    classification: SecurityClassification | None
    universe: UniverseEligibility
    fundamental_result: FundamentalScreenResult | None
    fundamental_criteria: tuple[FundamentalCriterionResult, ...]
    trend_template: TrendTemplateResult
    relative_strength: RelativeStrengthResult
    vcp: VCPResult
    technical_score: TechnicalScore
    freshness: DataFreshness
    status: CandidateStatus
    rank: int | None
    failed_requirements: tuple[str, ...]
    indeterminate_requirements: tuple[str, ...]
    explanation: str


@dataclass(frozen=True)
class AnalysisScanResult:
    scan_id: str
    scanned_at: datetime
    as_of: datetime
    session_date: date
    requested_start: date
    requested_end: date
    benchmark_symbol: str
    status: ScanStatus
    candidates: tuple[CandidateAnalysis, ...]
    issues: tuple[str, ...]
    dataset_provider: str
    dataset_feed: str
    price_adjustment: str
    timeframe: str
    dataset_initialized_at: datetime
    rules: Mapping[str, str | Decimal | int | float | None]
    input_bars: tuple[DailyBar, ...]
    market_regime_assessment: MarketRegimeAssessment | None = None

    def __post_init__(self) -> None:
        for name, value in (("scanned_at", self.scanned_at), ("as_of", self.as_of)):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError(f"{name} must be timezone-aware")
        if (
            self.dataset_initialized_at.tzinfo is None
            or self.dataset_initialized_at.utcoffset() is None
        ):
            raise ValueError("dataset_initialized_at must be timezone-aware")
        if not self.scan_id:
            raise ValueError("scan_id must not be empty")
        if not self.benchmark_symbol:
            raise ValueError("benchmark_symbol must not be empty")
        if self.requested_start > self.requested_end:
            raise ValueError("requested_start must be on or before requested_end")
