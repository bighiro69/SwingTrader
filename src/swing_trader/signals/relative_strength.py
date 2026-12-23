from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Mapping

from swing_trader.fundamentals.models import CriterionStatus
from swing_trader.indicators.technical import TechnicalIndicatorSnapshot
from swing_trader.signals.models import RelativeStrengthResult


_PERIODS = ("3m", "6m", "12m")
_MIN_PERCENTILE = Decimal("80")
_PERCENTILE_LOW = Decimal("1")
_PERCENTILE_HIGH = Decimal("99")


class RelativeStrengthEngine:
    """Rank weighted stock excess returns within the eligible scanned universe."""

    def rank(
        self,
        snapshots: Mapping[str, TechnicalIndicatorSnapshot],
        eligibility: Mapping[str, CriterionStatus],
        industries: Mapping[str, str | None],
    ) -> dict[str, RelativeStrengthResult]:
        stock_returns: dict[str, dict[str, Decimal | None]] = {}
        benchmark_returns: dict[str, dict[str, Decimal | None]] = {}
        excess_returns: dict[str, dict[str, Decimal | None]] = {}
        weighted: dict[str, Decimal | None] = {}
        normalized_industries = {
            symbol: (industry.strip() or None) if industry else None
            for symbol, industry in industries.items()
        }
        for symbol, snapshot in snapshots.items():
            relative = snapshot.relative_performance
            stock_returns[symbol] = {}
            benchmark_returns[symbol] = {}
            excess_returns[symbol] = {}
            for period in _PERIODS:
                values = relative.periods.get(period)
                stock_returns[symbol][period] = (
                    _decimal(values.stock_return_pct.value) if values else None
                )
                benchmark_returns[symbol][period] = (
                    _decimal(values.benchmark_return_pct.value) if values else None
                )
                excess_returns[symbol][period] = (
                    _decimal(values.excess_return_pct.value) if values else None
                )
            weighted[symbol] = _decimal(
                relative.weighted_excess_return_pct.value
            )

        rankable = {
            symbol: value
            for symbol, value in weighted.items()
            if eligibility.get(symbol) is CriterionStatus.PASS and value is not None
        }
        percentiles = _percentiles(rankable)

        industry_returns: dict[str, list[Decimal]] = defaultdict(list)
        for symbol, value in rankable.items():
            industry = normalized_industries.get(symbol)
            if industry:
                industry_returns[industry].append(value)
        industry_means = {
            industry: sum(values, Decimal("0")) / len(values)
            for industry, values in industry_returns.items()
        }
        industry_percentiles = _percentiles(industry_means)

        results: dict[str, RelativeStrengthResult] = {}
        for symbol in snapshots:
            raw = weighted[symbol]
            percentile = percentiles.get(symbol)
            industry = normalized_industries.get(symbol)
            industry_percentile = (
                industry_percentiles.get(industry) if industry is not None else None
            )
            if raw is None:
                status = CriterionStatus.INDETERMINATE
                explanation = (
                    "One or more aligned 3-, 6-, or 12-month stock/benchmark returns "
                    "are unavailable."
                )
            elif eligibility.get(symbol) is not CriterionStatus.PASS:
                status = CriterionStatus.INDETERMINATE
                explanation = (
                    "RS percentile is not assigned because the symbol is not confirmed "
                    "eligible for the scanned universe."
                )
            elif percentile is None:
                status = CriterionStatus.INDETERMINATE
                explanation = (
                    "At least two eligible symbols with complete benchmark-aligned "
                    "returns are required for an in-universe percentile."
                )
            elif percentile >= _MIN_PERCENTILE:
                status = CriterionStatus.PASS
                explanation = (
                    f"Weighted excess return ranks at percentile {percentile} "
                    "within the eligible scanned universe."
                )
            else:
                status = CriterionStatus.FAIL
                explanation = (
                    f"RS percentile {percentile} is below the required "
                    f"{_MIN_PERCENTILE}."
                )
            results[symbol] = RelativeStrengthResult(
                symbol=symbol,
                status=status,
                stock_returns_pct=stock_returns[symbol],
                benchmark_returns_pct=benchmark_returns[symbol],
                excess_returns_pct=excess_returns[symbol],
                weighted_relative_return_pct=raw,
                percentile=percentile,
                eligible_universe_count=len(rankable),
                industry=industry,
                industry_percentile=industry_percentile,
                explanation=explanation,
            )
        return results


def _percentiles(values: Mapping[str, Decimal]) -> dict[str, Decimal]:
    if len(values) < 2:
        return {}
    ordered = sorted(values.items(), key=lambda item: (item[1], item[0]))
    grouped_ranks: dict[Decimal, list[int]] = defaultdict(list)
    for rank, (_, value) in enumerate(ordered, start=1):
        grouped_ranks[value].append(rank)
    percentiles: dict[str, Decimal] = {}
    denominator = Decimal(len(ordered) - 1)
    span = _PERCENTILE_HIGH - _PERCENTILE_LOW
    for symbol, value in ordered:
        ranks = grouped_ranks[value]
        midrank = (Decimal(ranks[0]) + Decimal(ranks[-1])) / Decimal("2")
        percentile = _PERCENTILE_LOW + span * (midrank - 1) / denominator
        percentiles[symbol] = min(
            _PERCENTILE_HIGH,
            max(_PERCENTILE_LOW, percentile),
        )
    return percentiles


def _decimal(value: float | None) -> Decimal | None:
    return Decimal(str(value)) if value is not None else None
