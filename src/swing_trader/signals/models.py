from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Mapping

from swing_trader.fundamentals.models import CriterionStatus


class VCPStatus(StrEnum):
    DETECTED = "DETECTED"
    NOT_DETECTED = "NOT_DETECTED"
    INDETERMINATE = "INDETERMINATE"


@dataclass(frozen=True)
class TrendCondition:
    name: str
    status: CriterionStatus
    value: Decimal | None
    threshold: Decimal | None
    explanation: str


@dataclass(frozen=True)
class TrendTemplateResult:
    symbol: str
    as_of: date | None
    price: Decimal | None
    status: CriterionStatus
    conditions: tuple[TrendCondition, ...]
    explanation: str

    @property
    def qualified(self) -> bool:
        return (
            self.status is CriterionStatus.PASS
            and len(self.conditions) == 8
            and all(item.status is CriterionStatus.PASS for item in self.conditions)
        )


@dataclass(frozen=True)
class RelativeStrengthResult:
    symbol: str
    status: CriterionStatus
    stock_returns_pct: Mapping[str, Decimal | None]
    benchmark_returns_pct: Mapping[str, Decimal | None]
    excess_returns_pct: Mapping[str, Decimal | None]
    weighted_relative_return_pct: Decimal | None
    percentile: Decimal | None
    eligible_universe_count: int
    industry: str | None
    industry_percentile: Decimal | None
    explanation: str

    @property
    def qualified(self) -> bool:
        return (
            self.status is CriterionStatus.PASS
            and self.percentile is not None
            and self.percentile >= Decimal("80")
        )


@dataclass(frozen=True)
class VCPContraction:
    peak_date: date
    trough_date: date
    peak_price: Decimal
    trough_price: Decimal
    depth_pct: Decimal
    duration_sessions: int


@dataclass(frozen=True)
class VCPMeasurement:
    name: str
    value: Decimal | None
    points: Decimal | None
    max_points: Decimal
    explanation: str


@dataclass(frozen=True)
class VCPResult:
    symbol: str
    status: VCPStatus
    confidence: Decimal | None
    pivot_price: Decimal | None
    pivot_date: date | None
    prior_advance_pct: Decimal | None
    contractions: tuple[VCPContraction, ...]
    measurements: tuple[VCPMeasurement, ...]
    explanation: str


@dataclass(frozen=True)
class ScoreComponent:
    name: str
    points: Decimal | None
    max_points: Decimal
    complete: bool
    explanation: str
    measurements: Mapping[str, Decimal | str | None]


@dataclass(frozen=True)
class TechnicalScore:
    score: Decimal | None
    partial_points: Decimal
    complete: bool
    high_relative_strength_bonus: Decimal
    components: tuple[ScoreComponent, ...]
    explanation: str


@dataclass(frozen=True)
class MarketConditionsResult:
    status: CriterionStatus
    conditions: tuple[TrendCondition, ...]
    explanation: str
