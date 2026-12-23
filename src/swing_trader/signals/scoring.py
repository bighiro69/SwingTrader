from __future__ import annotations

from decimal import Decimal

from swing_trader.fundamentals.models import CriterionStatus
from swing_trader.indicators.technical import TechnicalIndicatorSnapshot
from swing_trader.signals.models import (
    MarketConditionsResult,
    RelativeStrengthResult,
    ScoreComponent,
    TechnicalScore,
    TrendCondition,
    TrendTemplateResult,
    VCPResult,
    VCPStatus,
)


class EntrySetupEvaluator:
    def evaluate(
        self,
        vcp: VCPResult,
        current_price: Decimal | None,
    ) -> ScoreComponent:
        if vcp.status is VCPStatus.INDETERMINATE:
            return ScoreComponent(
                "entry_setup_quality",
                None,
                Decimal("20"),
                False,
                "Entry setup is indeterminate because VCP/pivot inputs are incomplete.",
                {"pivot_price": vcp.pivot_price, "current_price": current_price},
            )
        if vcp.pivot_price is None:
            return ScoreComponent(
                "entry_setup_quality",
                Decimal("0"),
                Decimal("20"),
                True,
                "No identifiable VCP pivot is available; no entry-setup points awarded.",
                {"pivot_price": None, "current_price": current_price},
            )
        if current_price is None or current_price <= 0:
            return ScoreComponent(
                "entry_setup_quality",
                None,
                Decimal("20"),
                False,
                "Current completed-session price is unavailable.",
                {"pivot_price": vcp.pivot_price, "current_price": current_price},
            )

        if current_price <= vcp.pivot_price:
            distance_pct = (
                vcp.pivot_price - current_price
            ) / vcp.pivot_price * Decimal("100")
            points = _clamp(Decimal("1") - distance_pct / Decimal("8")) * Decimal("20")
            relation = "below or at"
        else:
            distance_pct = (
                current_price - vcp.pivot_price
            ) / vcp.pivot_price * Decimal("100")
            points = _clamp(Decimal("1") - distance_pct / Decimal("2")) * Decimal("20")
            relation = "above"
        return ScoreComponent(
            "entry_setup_quality",
            points,
            Decimal("20"),
            True,
            (
                "Entry score rewards a price within 8% below the pivot; a price above "
                "pivot receives credit only within a 2% breakout zone."
            ),
            {
                "pivot_price": vcp.pivot_price,
                "current_price": current_price,
                "distance_from_pivot_pct": distance_pct,
                "price_relation": relation,
            },
        )


class MarketConditionsEvaluator:
    """Score broad-market trend using the S&P 500 proxy's completed daily data."""

    def evaluate(
        self,
        benchmark: TechnicalIndicatorSnapshot,
        benchmark_price: Decimal | None,
    ) -> MarketConditionsResult:
        sma50 = _decimal(benchmark.sma.get(50).value if benchmark.sma.get(50) else None)
        sma200 = _decimal(benchmark.sma.get(200).value if benchmark.sma.get(200) else None)
        conditions = (
            _market_condition(
                "benchmark_above_sma_50",
                benchmark_price,
                sma50,
                "SPY close must be above its 50-session SMA.",
            ),
            _market_condition(
                "benchmark_above_sma_200",
                benchmark_price,
                sma200,
                "SPY close must be above its 200-session SMA.",
            ),
            _market_condition(
                "benchmark_sma_50_above_sma_200",
                sma50,
                sma200,
                "SPY 50-session SMA must be above its 200-session SMA.",
            ),
        )
        statuses = {condition.status for condition in conditions}
        status = (
            CriterionStatus.FAIL
            if CriterionStatus.FAIL in statuses
            else CriterionStatus.INDETERMINATE
            if CriterionStatus.INDETERMINATE in statuses
            else CriterionStatus.PASS
        )
        explanation = (
            "Market-regime measures use SPY as the S&P 500 proxy."
            if status is not CriterionStatus.INDETERMINATE
            else "One or more broad-market trend inputs are unavailable."
        )
        return MarketConditionsResult(status, conditions, explanation)


class TechnicalScoreCalculator:
    TREND_MAX = Decimal("20")
    RELATIVE_STRENGTH_MAX = Decimal("20")
    VCP_MAX = Decimal("25")
    ENTRY_MAX = Decimal("20")
    MARKET_MAX = Decimal("15")
    HIGH_RS_BONUS = Decimal("2")

    def calculate(
        self,
        trend: TrendTemplateResult,
        relative_strength: RelativeStrengthResult,
        vcp: VCPResult,
        entry_setup: ScoreComponent,
        market_conditions: MarketConditionsResult,
    ) -> TechnicalScore:
        components = (
            self._trend_component(trend),
            self._relative_component(relative_strength),
            self._vcp_component(vcp),
            entry_setup,
            self._market_component(market_conditions),
        )
        complete = all(component.complete and component.points is not None for component in components)
        bonus = (
            self.HIGH_RS_BONUS
            if relative_strength.percentile is not None
            and relative_strength.percentile >= Decimal("90")
            else Decimal("0")
        )
        partial = min(
            Decimal("100"),
            sum(
                (component.points or Decimal("0") for component in components),
                Decimal("0"),
            )
            + bonus,
        )
        score = partial if complete else None
        explanation = (
            f"Complete score {score}/100 including {bonus} RS bonus points."
            if complete
            else "Score is incomplete; unavailable component points were not redistributed: "
            + ", ".join(
                component.name
                for component in components
                if not component.complete or component.points is None
            )
            + "."
        )
        return TechnicalScore(
            score=score,
            partial_points=partial,
            complete=complete,
            high_relative_strength_bonus=bonus,
            components=components,
            explanation=explanation,
        )

    def _trend_component(self, result: TrendTemplateResult) -> ScoreComponent:
        passed = sum(
            condition.status is CriterionStatus.PASS
            for condition in result.conditions
        )
        unknown = sum(
            condition.status is CriterionStatus.INDETERMINATE
            for condition in result.conditions
        )
        points = self.TREND_MAX * Decimal(passed) / Decimal("8")
        return ScoreComponent(
            "trend_strength",
            points,
            self.TREND_MAX,
            unknown == 0 and len(result.conditions) == 8,
            result.explanation,
            {"passed_conditions": Decimal(passed), "indeterminate_conditions": Decimal(unknown)},
        )

    def _relative_component(self, result: RelativeStrengthResult) -> ScoreComponent:
        stock_points = (
            Decimal("16") * result.percentile / Decimal("99")
            if result.percentile is not None
            else None
        )
        industry_points = (
            Decimal("4") * result.industry_percentile / Decimal("99")
            if result.industry_percentile is not None
            else None
        )
        known_points = [
            item for item in (stock_points, industry_points) if item is not None
        ]
        points = (
            sum(known_points, Decimal("0"))
            if known_points
            else None
        )
        complete = stock_points is not None and industry_points is not None
        return ScoreComponent(
            "relative_strength",
            points,
            self.RELATIVE_STRENGTH_MAX,
            complete,
            (
                "16 points are based on universe RS percentile and 4 points on industry-group "
                "RS percentile; the >=90 stock-percentile bonus is recorded separately."
                if complete
                else "Stock and/or industry percentile is unavailable; no points were reweighted."
            ),
            {
                "stock_percentile": result.percentile,
                "industry_percentile": result.industry_percentile,
                "weighted_relative_return_pct": result.weighted_relative_return_pct,
            },
        )

    def _vcp_component(self, result: VCPResult) -> ScoreComponent:
        points = (
            self.VCP_MAX * result.confidence / Decimal("100")
            if result.confidence is not None
            else None
        )
        return ScoreComponent(
            "vcp_quality",
            points,
            self.VCP_MAX,
            points is not None,
            result.explanation,
            {
                "confidence_pct": result.confidence,
                "pivot_price": result.pivot_price,
                "contraction_count": Decimal(len(result.contractions)),
            },
        )

    def _market_component(
        self,
        result: MarketConditionsResult,
    ) -> ScoreComponent:
        passed = sum(
            condition.status is CriterionStatus.PASS
            for condition in result.conditions
        )
        unknown = sum(
            condition.status is CriterionStatus.INDETERMINATE
            for condition in result.conditions
        )
        points = Decimal("5") * Decimal(passed)
        return ScoreComponent(
            "market_conditions",
            points,
            self.MARKET_MAX,
            unknown == 0 and len(result.conditions) == 3,
            result.explanation,
            {"passed_conditions": Decimal(passed), "indeterminate_conditions": Decimal(unknown)},
        )


def _market_condition(
    name: str,
    left: Decimal | None,
    right: Decimal | None,
    explanation: str,
) -> TrendCondition:
    if left is None or right is None:
        return TrendCondition(
            name,
            CriterionStatus.INDETERMINATE,
            left,
            right,
            f"{explanation} One or more values are unavailable.",
        )
    return TrendCondition(
        name,
        CriterionStatus.PASS if left > right else CriterionStatus.FAIL,
        left,
        right,
        explanation,
    )


def _decimal(value: float | None) -> Decimal | None:
    return Decimal(str(value)) if value is not None else None


def _clamp(value: Decimal) -> Decimal:
    return min(Decimal("1"), max(Decimal("0"), value))
