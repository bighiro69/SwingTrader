from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from urllib.parse import urlparse


class ObservationKind(StrEnum):
    ACTUAL_DISCLOSED_TRADE = "ACTUAL_DISCLOSED_TRADE"
    WATCHLIST_CANDIDATE = "WATCHLIST_CANDIDATE"
    SETUP_OBSERVATION = "SETUP_OBSERVATION"
    STRATEGY_OBSERVATION = "STRATEGY_OBSERVATION"
    MARKET_COMMENTARY = "MARKET_COMMENTARY"


class SignalType(StrEnum):
    BREAKOUT = "BREAKOUT"
    PULLBACK = "PULLBACK"
    EPISODIC_PIVOT = "EPISODIC_PIVOT"
    TREND = "TREND"
    MARKET = "MARKET"
    OTHER = "OTHER"


class VerificationStatus(StrEnum):
    UNVERIFIED = "UNVERIFIED"
    SOURCE_VERIFIED = "SOURCE_VERIFIED"
    PUBLICATION_TIME_UNVERIFIED = "PUBLICATION_TIME_UNVERIFIED"
    CONTRADICTED = "CONTRADICTED"


@dataclass(frozen=True)
class TraderProfile:
    trader_id: str
    display_name: str
    aliases: tuple[str, ...]
    reference_url: str
    live_observation_source: bool
    limitations: tuple[str, ...] = ()


@dataclass(frozen=True)
class TraderObservation:
    observation_id: str
    trader_id: str
    source_id: str
    source_url: str
    published_at: datetime | None
    retrieved_at: datetime
    symbol: str | None
    instrument_id: str | None
    signal_type: SignalType
    observation_kind: ObservationKind
    disclosed_entry: Decimal | None = None
    disclosed_stop: Decimal | None = None
    disclosed_target: Decimal | None = None
    actual_trade_explicit: bool = False
    verification_status: VerificationStatus = VerificationStatus.UNVERIFIED
    publication_time_verified: bool = False
    underlying_signal_id: str | None = None
    quality_limitations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not all((self.observation_id, self.trader_id, self.source_id)):
            raise ValueError("observation, trader, and source IDs are required")
        parsed = urlparse(self.source_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("source_url must be an HTTP(S) reference")
        if self.retrieved_at.tzinfo is None or self.retrieved_at.utcoffset() is None:
            raise ValueError("retrieved_at must be timezone-aware")
        if self.published_at is not None and (self.published_at.tzinfo is None or self.published_at.utcoffset() is None):
            raise ValueError("published_at must be timezone-aware when supplied")
        if self.publication_time_verified and self.published_at is None:
            raise ValueError("a verified publication time requires published_at")
        if self.symbol is not None and not self.symbol.strip():
            raise ValueError("symbol must be non-empty when supplied")
        for value in (self.disclosed_entry, self.disclosed_stop, self.disclosed_target):
            if value is not None and (not value.is_finite() or value <= 0):
                raise ValueError("explicit disclosed prices must be finite and positive")
        if self.observation_kind is ObservationKind.ACTUAL_DISCLOSED_TRADE and not self.actual_trade_explicit:
            raise ValueError("actual trade classification requires explicit source disclosure")
        if self.observation_kind is not ObservationKind.ACTUAL_DISCLOSED_TRADE and self.actual_trade_explicit:
            raise ValueError("a non-trade observation cannot be marked as an actual trade")

    @property
    def usable_at(self) -> datetime | None:
        if not self.publication_time_verified or self.published_at is None:
            return None
        if self.verification_status in (VerificationStatus.UNVERIFIED, VerificationStatus.CONTRADICTED):
            return None
        return self.published_at


@dataclass(frozen=True)
class InternalCandidate:
    candidate_id: str
    symbol: str
    strategy: str
    signal_at: datetime
    market_regime: str
    reference_price: Decimal

    def __post_init__(self) -> None:
        if not all((self.candidate_id, self.symbol, self.strategy, self.market_regime)):
            raise ValueError("internal candidate identity, symbol, strategy and regime are required")
        if self.signal_at.tzinfo is None or self.signal_at.utcoffset() is None:
            raise ValueError("signal_at must be timezone-aware")
        if not self.reference_price.is_finite() or self.reference_price <= 0:
            raise ValueError("reference_price must be finite and positive")


@dataclass(frozen=True)
class TraderComparison:
    comparison_id: str
    run_id: str
    candidate_id: str
    symbol: str
    external_observation_id: str
    usable_for_asof_variant: bool
    publication_lag_seconds: Decimal
    trader_id: str
    source_id: str
    signal_agreement: bool | None
    market_regime: str
    outcome_horizon_sessions: int
    subsequent_return_pct: Decimal | None
    maximum_favorable_excursion_pct: Decimal | None
    maximum_adverse_excursion_pct: Decimal | None
    outcome_limitation: str


@dataclass(frozen=True)
class CandidateComparisonSummary:
    candidate_id: str
    symbol: str
    overlap: bool
    independent_trader_count: int
    observation_count: int
    strategy_agreement_count: int
    earliest_publication_lag_seconds: Decimal | None
    regime: str
    subsequent_return_pct: Decimal | None
    maximum_favorable_excursion_pct: Decimal | None
    maximum_adverse_excursion_pct: Decimal | None

