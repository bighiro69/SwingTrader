from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum

UTC = timezone.utc


class Regime(StrEnum):
    FAVORABLE = "FAVORABLE"
    CAUTIOUS = "CAUTIOUS"
    UNFAVORABLE = "UNFAVORABLE"
    INDETERMINATE = "INDETERMINATE"


@dataclass(frozen=True)
class IndexMarketCondition:
    symbol: str
    price: Decimal
    sma_50: Decimal
    sma_200: Decimal
    sma_50_slope_pct: Decimal
    sma_200_slope_pct: Decimal
    observed_at: datetime
    source: str
    source_id: str
    available_at: datetime | None = None
    availability_verified: bool = True

    def __post_init__(self) -> None:
        _validate_provenance(self.observed_at, self.source, self.source_id)
        if self.available_at is not None and (self.available_at.tzinfo is None or self.available_at.utcoffset() is None):
            raise ValueError("index availability timestamp must be timezone-aware")
        if min(self.price, self.sma_50, self.sma_200) <= 0:
            raise ValueError("index prices and moving averages must be positive")


@dataclass(frozen=True)
class BreadthObservation:
    percent_above_50_day: Decimal
    observed_at: datetime
    source: str
    source_id: str
    available_at: datetime | None = None
    availability_verified: bool = True

    def __post_init__(self) -> None:
        _validate_provenance(self.observed_at, self.source, self.source_id)
        if self.available_at is not None and (self.available_at.tzinfo is None or self.available_at.utcoffset() is None):
            raise ValueError("breadth availability timestamp must be timezone-aware")
        if not Decimal("0") <= self.percent_above_50_day <= Decimal("100"):
            raise ValueError("breadth percentage must be between 0 and 100")


@dataclass(frozen=True)
class VIXObservation:
    value: Decimal
    observed_at: datetime
    source: str
    source_id: str
    available_at: datetime | None = None
    availability_verified: bool = True

    def __post_init__(self) -> None:
        _validate_provenance(self.observed_at, self.source, self.source_id)
        if self.available_at is not None and (self.available_at.tzinfo is None or self.available_at.utcoffset() is None):
            raise ValueError("VIX availability timestamp must be timezone-aware")
        if self.value <= 0:
            raise ValueError("VIX must be positive")


@dataclass(frozen=True)
class MarketRegimePolicy:
    slope_50_lookback_sessions: int = 10
    slope_200_lookback_sessions: int = 20
    favorable_risk_pct: Decimal = Decimal("0.50")
    cautious_risk_pct: Decimal = Decimal("0.25")
    unfavorable_risk_pct: Decimal = Decimal("0")
    max_input_age: timedelta = timedelta(days=2)
    reference_configuration: str = "exact_index"

    def __post_init__(self) -> None:
        if self.reference_configuration not in {"exact_index", "sip_proxy_research"}:
            raise ValueError("reference_configuration must be exact_index or sip_proxy_research")
        if min(self.favorable_risk_pct, self.cautious_risk_pct, self.unfavorable_risk_pct) < 0:
            raise ValueError("risk limits cannot be negative")
        if self.max_input_age <= timedelta(0):
            raise ValueError("max_input_age must be positive")

    @property
    def complete(self) -> bool:
        return self.slope_50_lookback_sessions > 0 and self.slope_200_lookback_sessions > 0

    @property
    def required_references(self) -> tuple[tuple[str, str], ...]:
        if self.reference_configuration == "sip_proxy_research":
            return (("SPX", "SPY"), ("NDX", "QQQ"))
        return (("SPX", "SPX"), ("NDX", "NDX"))


@dataclass(frozen=True)
class IndexAssessment:
    symbol: str
    status: str
    explanation: str


@dataclass(frozen=True)
class MarketRegimeAssessment:
    as_of: datetime
    classification: Regime
    permitted_risk_pct: Decimal
    index_assessments: tuple[IndexAssessment, ...]
    breadth_status: str
    vix_status: str
    data_quality: tuple[str, ...]
    explanation: str
    reference_configuration: str = "exact_index"
    research_only: bool = False


def _validate_provenance(observed_at: datetime, source: str, source_id: str) -> None:
    if observed_at.tzinfo is None or observed_at.utcoffset() is None:
        raise ValueError("observation timestamps must be timezone-aware")
    if not source.strip() or not source_id.strip():
        raise ValueError("observations require source and source_id")


class MarketRegimeEngine:
    """Deterministic regime assessment over caller-supplied, provenance-rich inputs."""

    def __init__(self, policy: MarketRegimePolicy) -> None:
        self.policy = policy

    def assess(self, as_of: datetime, indices: tuple[IndexMarketCondition, ...],
               breadth: BreadthObservation | None, vix: VIXObservation | None) -> MarketRegimeAssessment:
        if as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("as_of must be timezone-aware")
        cutoff = as_of.astimezone(UTC)
        quality: list[str] = []
        expected_symbols = {symbol for _, symbol in self.policy.required_references}
        supplied_symbols = {item.symbol.upper() for item in indices}
        if supplied_symbols - expected_symbols:
            quality.append("market regime input contains references outside the explicitly selected configuration")
        valid: dict[str, IndexMarketCondition] = {}
        for item in indices:
            symbol = item.symbol.upper()
            if symbol in valid:
                quality.append(f"duplicate index input: {symbol}")
            elif (item.available_at or item.observed_at).astimezone(UTC) > cutoff:
                quality.append(f"future index input: {symbol}")
            elif cutoff - (item.available_at or item.observed_at).astimezone(UTC) > self.policy.max_input_age:
                quality.append(f"stale index input: {symbol}")
            elif not item.availability_verified:
                quality.append(f"unverified publication availability: {symbol}")
            else:
                valid[symbol] = item
        if not self.policy.complete:
            quality.append("policy incomplete: explicit unfavorable index thresholds are required")
        assessments: list[IndexAssessment] = []
        unfavorable = False
        all_favorable = True
        proxy_mode = self.policy.reference_configuration == "sip_proxy_research"
        for benchmark_label, symbol in self.policy.required_references:
            item = valid.get(symbol)
            display_label = f"{benchmark_label} (proxy: {symbol})" if proxy_mode else benchmark_label
            if item is None:
                assessments.append(IndexAssessment(display_label, "INDETERMINATE", "missing or invalid input"))
                all_favorable = False
                quality.append(f"missing usable {display_label} input")
                continue
            condition = (item.price > item.sma_50 and item.price > item.sma_200
                         and item.sma_50 > item.sma_200
                         and item.sma_50_slope_pct > 0 and item.sma_200_slope_pct > 0)
            violates = (item.price < item.sma_200 or
                        (item.sma_50 < item.sma_200 and item.sma_50_slope_pct < 0))
            unfavorable |= bool(violates)
            all_favorable &= condition
            assessments.append(IndexAssessment(display_label, "UNFAVORABLE" if violates else "FAVORABLE" if condition else "MIXED",
                f"price={item.price}, SMA50={item.sma_50}, SMA200={item.sma_200}, slopes={item.sma_50_slope_pct}/{item.sma_200_slope_pct}%"))
        breadth_status = self._fresh_status(breadth, cutoff, "breadth", quality)
        if breadth is not None and breadth_status == "AVAILABLE":
            breadth_status = "STRONG" if breadth.percent_above_50_day > 60 else "WEAK" if breadth.percent_above_50_day < 40 else "MIXED"
        vix_status = self._fresh_status(vix, cutoff, "VIX", quality)
        if vix is not None and vix_status == "AVAILABLE":
            vix_status = "NORMAL" if vix.value < 20 else "ELEVATED" if vix.value <= 30 else "HIGH"
        if unfavorable:
            regime = Regime.UNFAVORABLE
        elif quality or not self.policy.complete or breadth_status in ("MISSING", "STALE", "FUTURE") or vix_status in ("MISSING", "STALE", "FUTURE"):
            regime = Regime.INDETERMINATE
        elif all_favorable and breadth_status == "STRONG" and vix_status == "NORMAL":
            regime = Regime.FAVORABLE
        else:
            regime = Regime.CAUTIOUS
        risk = {Regime.FAVORABLE: self.policy.favorable_risk_pct, Regime.CAUTIOUS: self.policy.cautious_risk_pct,
                Regime.UNFAVORABLE: self.policy.unfavorable_risk_pct, Regime.INDETERMINATE: Decimal("0")}[regime]
        configuration = self.policy.reference_configuration
        label = "SPY/QQQ research proxies for SPX/NDX" if proxy_mode else "exact SPX/NDX indices"
        return MarketRegimeAssessment(cutoff, regime, risk, tuple(assessments), breadth_status, vix_status,
            tuple(quality), f"{regime.value}: permitted risk {risk}% per trade; breadth {breadth_status}; VIX {vix_status}; references={label}.",
            configuration, proxy_mode)

    def _fresh_status(self, item, cutoff: datetime, name: str, quality: list[str]) -> str:
        if item is None:
            quality.append(f"missing {name} observation")
            return "MISSING"
        observed = (item.available_at or item.observed_at).astimezone(UTC)
        if observed > cutoff:
            quality.append(f"future {name} observation")
            return "FUTURE"
        if cutoff - observed > self.policy.max_input_age:
            quality.append(f"stale {name} observation")
            return "STALE"
        if not item.availability_verified:
            quality.append(f"unverified {name} publication availability")
            return "UNVERIFIED"
        return "AVAILABLE"
