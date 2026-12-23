from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal
from enum import StrEnum
import hashlib
import json
from typing import Mapping, Sequence

from swing_trader.data.historical_bars import DailyBar
from swing_trader.trader_intelligence.models import (
    CandidateComparisonSummary, InternalCandidate, ObservationKind,
    TraderComparison, TraderObservation,
)


class ResearchVariant(StrEnum):
    BASELINE = "BASELINE"
    TRADER_OVERLAP_RANK = "TRADER_OVERLAP_RANK"
    TRADER_OVERLAP_FILTER = "TRADER_OVERLAP_FILTER"


_MATCHABLE = frozenset({ObservationKind.ACTUAL_DISCLOSED_TRADE,
    ObservationKind.WATCHLIST_CANDIDATE, ObservationKind.SETUP_OBSERVATION})


class TraderIntelligenceService:
    """Observation-only comparison. It has no scoring or execution interface."""

    def compare(self, *, run_id: str, candidates: Sequence[InternalCandidate],
                observations: Sequence[TraderObservation],
                bars_by_symbol: Mapping[str, Sequence[DailyBar]],
                horizon_sessions: int = 20) -> tuple[tuple[TraderComparison, ...], tuple[CandidateComparisonSummary, ...]]:
        if not run_id.strip() or horizon_sessions < 1:
            raise ValueError("run_id and a positive outcome horizon are required")
        eligible = tuple(item for item in observations if item.observation_kind in _MATCHABLE
                         and item.symbol is not None and item.usable_at is not None)
        deduplicated: dict[tuple[str, str], TraderObservation] = {}
        for item in sorted(eligible, key=lambda obs: obs.usable_at):
            origin = item.underlying_signal_id or item.observation_id
            deduplicated.setdefault((item.trader_id, origin), item)
        comparisons: list[TraderComparison] = []
        summaries: list[CandidateComparisonSummary] = []
        for candidate in candidates:
            matched = [item for item in deduplicated.values()
                if item.symbol.upper() == candidate.symbol.upper()]
            matched_rows: list[TraderComparison] = []
            for observation in matched:
                available = observation.usable_at
                assert available is not None
                usable = available <= candidate.signal_at
                lag = Decimal(str((available - candidate.signal_at).total_seconds()))
                agreement = _strategy_agreement(candidate.strategy, observation.signal_type.value)
                outcome = _subsequent_path(candidate, available,
                    bars_by_symbol.get(candidate.symbol.upper(), ()), horizon_sessions)
                material = f"{run_id}|{candidate.candidate_id}|{observation.observation_id}"
                comparison = TraderComparison(hashlib.sha256(material.encode()).hexdigest(),
                    run_id, candidate.candidate_id, candidate.symbol.upper(), observation.observation_id,
                    usable, lag, observation.trader_id, observation.source_id, agreement,
                    candidate.market_regime, horizon_sessions, *outcome,
                    "Price path after the later of the internal signal and verified external publication; not the trader's return or fill.")
                comparisons.append(comparison)
                matched_rows.append(comparison)
            asof = [row for row in matched_rows if row.usable_for_asof_variant]
            distinct = {row.trader_id for row in asof}
            lags = [row.publication_lag_seconds for row in asof]
            outcome_rows = [row for row in asof if row.subsequent_return_pct is not None]
            summaries.append(CandidateComparisonSummary(candidate.candidate_id,
                candidate.symbol.upper(), bool(asof), len(distinct), len(asof),
                sum(row.signal_agreement is True for row in asof), min(lags) if lags else None,
                candidate.market_regime,
                _mean([row.subsequent_return_pct for row in outcome_rows]),
                _mean([row.maximum_favorable_excursion_pct for row in outcome_rows]),
                _mean([row.maximum_adverse_excursion_pct for row in outcome_rows])))
        return tuple(comparisons), tuple(summaries)

    @staticmethod
    def variant_candidates(variant: ResearchVariant, candidates: Sequence[InternalCandidate],
                           summaries: Sequence[CandidateComparisonSummary]) -> tuple[InternalCandidate, ...]:
        """Create explicit research ordering/filter experiments; never used by baseline by default."""
        by_id = {item.candidate_id: item for item in summaries}
        if variant is ResearchVariant.BASELINE:
            return tuple(candidates)
        if variant is ResearchVariant.TRADER_OVERLAP_FILTER:
            return tuple(item for item in candidates if by_id.get(item.candidate_id)
                         and by_id[item.candidate_id].overlap)
        if variant is ResearchVariant.TRADER_OVERLAP_RANK:
            return tuple(sorted(candidates, key=lambda item: (
                -(by_id[item.candidate_id].independent_trader_count if item.candidate_id in by_id else 0),
                -(by_id[item.candidate_id].strategy_agreement_count if item.candidate_id in by_id else 0),
                item.candidate_id)))
        raise ValueError(f"unsupported research variant: {variant}")


def make_observation_id(payload: Mapping[str, object]) -> str:
    stable = dict(payload)
    stable.pop("retrieved_at", None)
    encoded = json.dumps(stable, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _strategy_agreement(strategy: str, external_type: str) -> bool | None:
    normalized = strategy.upper()
    if external_type == "BREAKOUT":
        return normalized == "BREAKOUT"
    if external_type == "PULLBACK":
        return normalized == "PULLBACK"
    if external_type == "EPISODIC_PIVOT":
        return normalized in {"BREAKOUT", "EPISODIC_PIVOT"}
    return None


def _subsequent_path(candidate: InternalCandidate, available_at: datetime,
                     bars: Sequence[DailyBar], horizon: int):
    ordered = sorted((bar for bar in bars if bar.symbol.upper() == candidate.symbol.upper()
        and bar.timestamp.tzinfo is not None and bar.timestamp.utcoffset() is not None),
        key=lambda bar: bar.timestamp)
    anchor_candidates = [bar for bar in ordered
        if bar.timestamp >= max(candidate.signal_at, available_at)]
    if not anchor_candidates:
        return None, None, None
    anchor_bar = anchor_candidates[0]
    anchor = Decimal(str(anchor_bar.close))
    future = [bar for bar in ordered if bar.timestamp > anchor_bar.timestamp][:horizon]
    if not future:
        return None, None, None
    last = Decimal(str(future[-1].close))
    high = max(Decimal(str(bar.high)) for bar in future)
    low = min(Decimal(str(bar.low)) for bar in future)
    return ((last / anchor - 1) * 100, (high / anchor - 1) * 100,
            (low / anchor - 1) * 100)


def _mean(values: Sequence[Decimal | None]) -> Decimal | None:
    valid = [item for item in values if item is not None]
    return sum(valid, Decimal("0")) / len(valid) if valid else None
