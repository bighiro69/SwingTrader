from __future__ import annotations

from decimal import Decimal
from typing import Callable

from swing_trader.fundamentals.models import CriterionStatus
from swing_trader.indicators.technical import TechnicalIndicatorSnapshot
from swing_trader.signals.models import TrendCondition, TrendTemplateResult


class TrendTemplateEvaluator:
    """Evaluate the eight strict Minervini-style trend conditions."""

    def evaluate(
        self,
        snapshot: TechnicalIndicatorSnapshot,
        current_price: Decimal | None,
    ) -> TrendTemplateResult:
        sma50 = _decimal(snapshot.sma.get(50).value if snapshot.sma.get(50) else None)
        sma150 = _decimal(snapshot.sma.get(150).value if snapshot.sma.get(150) else None)
        sma200 = _decimal(snapshot.sma.get(200).value if snapshot.sma.get(200) else None)
        sma200_prior = _decimal(snapshot.sma_200_20_sessions_ago.value)
        high_52 = _decimal(snapshot.high_52_week.value)
        low_52 = _decimal(snapshot.low_52_week.value)
        conditions = (
            _compare(
                "price_above_sma_150",
                current_price,
                sma150,
                lambda price, average: price > average,
                "Latest completed close must be strictly above the 150-session SMA.",
            ),
            _compare(
                "price_above_sma_200",
                current_price,
                sma200,
                lambda price, average: price > average,
                "Latest completed close must be strictly above the 200-session SMA.",
            ),
            _compare(
                "sma_150_above_sma_200",
                sma150,
                sma200,
                lambda fast, slow: fast > slow,
                "The 150-session SMA must be strictly above the 200-session SMA.",
            ),
            _compare(
                "sma_200_trending_up",
                sma200,
                sma200_prior,
                lambda current, prior: current > prior,
                "The 200-session SMA must be higher than its value 20 completed sessions earlier.",
            ),
            _condition_five(sma50, sma150, sma200),
            _compare(
                "price_above_sma_50",
                current_price,
                sma50,
                lambda price, average: price > average,
                "Latest completed close must be strictly above the 50-session SMA.",
            ),
            _minimum_ratio(
                "price_at_least_30pct_above_52_week_low",
                current_price,
                low_52,
                Decimal("1.30"),
                "Price must be at least 30% above the 52-week low.",
            ),
            _minimum_ratio(
                "price_within_25pct_of_52_week_high",
                current_price,
                high_52,
                Decimal("0.75"),
                "Price must be no more than 25% below the 52-week high.",
            ),
        )
        statuses = {item.status for item in conditions}
        status = (
            CriterionStatus.FAIL
            if CriterionStatus.FAIL in statuses
            else CriterionStatus.INDETERMINATE
            if CriterionStatus.INDETERMINATE in statuses
            else CriterionStatus.PASS
        )
        if status is CriterionStatus.PASS:
            explanation = "All eight Trend Template conditions passed."
        else:
            failed = [item.name for item in conditions if item.status is CriterionStatus.FAIL]
            unknown = [
                item.name
                for item in conditions
                if item.status is CriterionStatus.INDETERMINATE
            ]
            explanation = (
                "Failed conditions: " + ", ".join(failed)
                if failed
                else "Indeterminate conditions: " + ", ".join(unknown)
            )
        return TrendTemplateResult(
            symbol=snapshot.symbol,
            as_of=snapshot.as_of,
            price=current_price,
            status=status,
            conditions=conditions,
            explanation=explanation,
        )


def _condition_five(
    sma50: Decimal | None,
    sma150: Decimal | None,
    sma200: Decimal | None,
) -> TrendCondition:
    if sma50 is None or sma150 is None or sma200 is None:
        return TrendCondition(
            "sma_50_above_sma_150_and_200",
            CriterionStatus.INDETERMINATE,
            sma50,
            None,
            "One or more moving averages required for the 50/150/200 ordering are unavailable.",
        )
    passed = sma50 > sma150 and sma50 > sma200
    return TrendCondition(
        "sma_50_above_sma_150_and_200",
        CriterionStatus.PASS if passed else CriterionStatus.FAIL,
        sma50,
        max(sma150, sma200),
        "The 50-session SMA must be strictly above both longer averages.",
    )


def _compare(
    name: str,
    left: Decimal | None,
    right: Decimal | None,
    comparator: Callable[[Decimal, Decimal], bool],
    explanation: str,
) -> TrendCondition:
    if left is None or right is None:
        return TrendCondition(
            name,
            CriterionStatus.INDETERMINATE,
            left,
            right,
            f"{explanation} One or both required values are unavailable.",
        )
    passed = comparator(left, right)
    return TrendCondition(
        name,
        CriterionStatus.PASS if passed else CriterionStatus.FAIL,
        left,
        right,
        explanation,
    )


def _minimum_ratio(
    name: str,
    price: Decimal | None,
    reference: Decimal | None,
    minimum_ratio: Decimal,
    explanation: str,
) -> TrendCondition:
    if price is None or reference is None or reference <= 0:
        return TrendCondition(
            name,
            CriterionStatus.INDETERMINATE,
            None,
            minimum_ratio,
            f"{explanation} Price or reference extreme is unavailable.",
        )
    ratio = price / reference
    passed = ratio >= minimum_ratio
    return TrendCondition(
        name,
        CriterionStatus.PASS if passed else CriterionStatus.FAIL,
        ratio,
        minimum_ratio,
        explanation,
    )


def _decimal(value: float | None) -> Decimal | None:
    return Decimal(str(value)) if value is not None else None
