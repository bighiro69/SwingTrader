from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import math
from typing import Sequence

from swing_trader.data.historical_bars import DailyBar
from swing_trader.signals.models import (
    VCPContraction,
    VCPMeasurement,
    VCPResult,
    VCPStatus,
)


@dataclass(frozen=True)
class VCPConfiguration:
    prior_advance_sessions: int = 126
    consolidation_sessions: int = 60
    pivot_radius: int = 2
    minimum_contraction_pct: Decimal = Decimal("3")
    maximum_contraction_pct: Decimal = Decimal("35")
    maximum_pivot_distance_pct: Decimal = Decimal("5")
    maximum_tight_range_pct: Decimal = Decimal("8")

    def __post_init__(self) -> None:
        if self.prior_advance_sessions < 20 or self.consolidation_sessions < 20:
            raise ValueError("VCP windows must each contain at least 20 sessions")
        if self.pivot_radius < 1:
            raise ValueError("pivot_radius must be positive")
        if not (
            Decimal("0")
            < self.minimum_contraction_pct
            < self.maximum_contraction_pct
        ):
            raise ValueError("VCP contraction bounds are invalid")
        if self.maximum_pivot_distance_pct <= 0 or self.maximum_tight_range_pct <= 0:
            raise ValueError("VCP pivot and tight-range limits must be positive")


class VCPAnalyzer:
    """Heuristic VCP detector with explicit measurements and confidence scoring."""

    def __init__(self, configuration: VCPConfiguration | None = None) -> None:
        self.configuration = configuration or VCPConfiguration()

    def analyze(
        self,
        symbol: str,
        bars: Sequence[DailyBar],
        expected_sessions: Sequence[date],
    ) -> VCPResult:
        required = (
            self.configuration.prior_advance_sessions
            + self.configuration.consolidation_sessions
        )
        sessions = tuple(expected_sessions[-required:])
        if len(sessions) < required:
            return _indeterminate(
                symbol,
                "Insufficient completed trading sessions for the configured prior-trend and base windows.",
            )
        by_date: dict[date, DailyBar] = {}
        for bar in bars:
            session = bar.timestamp.date()
            if session in sessions:
                if session in by_date:
                    return _indeterminate(
                        symbol,
                        f"Duplicate daily candles make {session.isoformat()} ambiguous.",
                    )
                by_date[session] = bar
        missing = [session for session in sessions if session not in by_date]
        if missing:
            return _indeterminate(
                symbol,
                "Missing completed candles in the VCP input window: "
                + ", ".join(item.isoformat() for item in missing),
            )
        ordered = [by_date[session] for session in sessions]
        if any(not _valid_bar(bar) for bar in ordered):
            return _indeterminate(symbol, "Invalid OHLCV data exists in the VCP input window.")

        prior_bars = ordered[: self.configuration.prior_advance_sessions]
        base_bars = ordered[self.configuration.prior_advance_sessions :]
        advance_pct = _prior_advance_pct(prior_bars)
        contractions = _contractions(base_bars, self.configuration)
        pivot, pivot_date = _pivot(base_bars, contractions)
        volume_ratio = _volume_ratio(base_bars)
        tight_range_pct = _tight_range_pct(base_bars)
        current_close = Decimal(str(base_bars[-1].close))
        pivot_distance_pct = (
            (pivot - current_close) / pivot * Decimal("100")
            if pivot is not None
            else None
        )

        progressive_score, progressive_ratio = _progressive_score(contractions)
        volume_score = (
            _clamp(Decimal("1") - volume_ratio) * Decimal("25")
            if volume_ratio is not None
            else None
        )
        tightness_score = (
            _tightness_score(tight_range_pct, pivot_distance_pct, self.configuration)
            if tight_range_pct is not None and pivot_distance_pct is not None
            else Decimal("0")
            if tight_range_pct is not None
            else None
        )
        prior_score = _prior_trend_score(advance_pct)
        structure_score, higher_low_ratio = _structure_score(contractions)
        measurements = (
            VCPMeasurement(
                "progressively_smaller_contractions",
                progressive_ratio,
                progressive_score,
                Decimal("30"),
                "Score is proportional to the share of successive contractions that are shallower.",
            ),
            VCPMeasurement(
                "volume_contraction",
                volume_ratio,
                volume_score,
                Decimal("25"),
                "Compares mean volume in the final 10 base sessions with the first 10; lower is favorable.",
            ),
            VCPMeasurement(
                "tightness_near_pivot",
                tight_range_pct,
                tightness_score,
                Decimal("20"),
                (
                    "Rewards a tight final 10-session high-low range and a close within 5% below pivot."
                    if pivot_distance_pct is not None
                    else "No valid contraction structure establishes a pivot; no tightness-near-pivot credit is awarded."
                ),
            ),
            VCPMeasurement(
                "prior_uptrend_quality",
                advance_pct,
                prior_score,
                Decimal("15"),
                "Requires at least a 30% low-to-subsequent-high advance in the prior 126 sessions.",
            ),
            VCPMeasurement(
                "consolidation_structure",
                higher_low_ratio,
                structure_score,
                Decimal("10"),
                "Requires two to four valid contractions and rewards successively higher troughs.",
            ),
        )
        confidence = (
            sum(
                (item.points or Decimal("0") for item in measurements),
                Decimal("0"),
            )
            if all(item.points is not None for item in measurements)
            else None
        )
        progressive_required = (
            max(1, math.ceil((len(contractions) - 1) / 2))
            if len(contractions) >= 2
            else 1
        )
        progressive_count = sum(
            later.depth_pct < earlier.depth_pct
            for earlier, later in zip(contractions, contractions[1:])
        )
        detected = (
            advance_pct is not None
            and advance_pct >= Decimal("30")
            and 2 <= len(contractions) <= 4
            and progressive_count >= progressive_required
            and volume_ratio is not None
            and volume_ratio < Decimal("1")
            and tight_range_pct is not None
            and tight_range_pct <= self.configuration.maximum_tight_range_pct
            and pivot_distance_pct is not None
            and Decimal("-1") <= pivot_distance_pct
            <= self.configuration.maximum_pivot_distance_pct
        )
        status = VCPStatus.DETECTED if detected else VCPStatus.NOT_DETECTED
        if detected:
            explanation = (
                "Prior advance, contraction structure, progressive depth, declining "
                "volume, and tight near-pivot price action meet the configured heuristic."
            )
        else:
            explanation = _not_detected_explanation(
                advance_pct,
                contractions,
                volume_ratio,
                tight_range_pct,
                pivot_distance_pct,
            )
        return VCPResult(
            symbol=symbol,
            status=status,
            confidence=confidence,
            pivot_price=pivot,
            pivot_date=pivot_date,
            prior_advance_pct=advance_pct,
            contractions=contractions,
            measurements=measurements,
            explanation=explanation,
        )


def _contractions(
    bars: Sequence[DailyBar],
    configuration: VCPConfiguration,
) -> tuple[VCPContraction, ...]:
    radius = configuration.pivot_radius
    turning_points: list[tuple[int, str]] = []
    highs = [bar.high for bar in bars]
    lows = [bar.low for bar in bars]
    for index in range(radius, len(bars) - radius):
        if (
            highs[index] > max(highs[index - radius : index])
            and highs[index] >= max(highs[index + 1 : index + radius + 1])
        ):
            turning_points.append((index, "peak"))
        if (
            lows[index] < min(lows[index - radius : index])
            and lows[index] <= min(lows[index + 1 : index + radius + 1])
        ):
            turning_points.append((index, "trough"))
    turning_points.sort(key=lambda point: point[0])

    contractions: list[VCPContraction] = []
    active_peak: int | None = None
    for index, kind in turning_points:
        if kind == "peak":
            active_peak = index
            continue
        if active_peak is None or index - active_peak < 4:
            continue
        peak_price = Decimal(str(bars[active_peak].high))
        trough_price = Decimal(str(bars[index].low))
        depth = (peak_price - trough_price) / peak_price * Decimal("100")
        if (
            configuration.minimum_contraction_pct
            <= depth
            <= configuration.maximum_contraction_pct
        ):
            contractions.append(
                VCPContraction(
                    peak_date=bars[active_peak].timestamp.date(),
                    trough_date=bars[index].timestamp.date(),
                    peak_price=peak_price,
                    trough_price=trough_price,
                    depth_pct=depth,
                    duration_sessions=index - active_peak,
                )
            )
        active_peak = None
    return tuple(contractions)


def _prior_advance_pct(bars: Sequence[DailyBar]) -> Decimal | None:
    if not bars:
        return None
    low_index = min(range(len(bars)), key=lambda index: bars[index].low)
    if low_index == len(bars) - 1:
        return Decimal("0")
    low = Decimal(str(bars[low_index].low))
    subsequent_high = max(Decimal(str(bar.high)) for bar in bars[low_index + 1 :])
    return (subsequent_high / low - Decimal("1")) * Decimal("100")


def _volume_ratio(bars: Sequence[DailyBar]) -> Decimal | None:
    if len(bars) < 20:
        return None
    first = sum(bar.volume for bar in bars[:10]) / 10
    last = sum(bar.volume for bar in bars[-10:]) / 10
    if first <= 0:
        return None
    return Decimal(str(last / first))


def _tight_range_pct(bars: Sequence[DailyBar]) -> Decimal | None:
    if len(bars) < 10:
        return None
    tail = bars[-10:]
    pivot = max(bar.high for bar in tail)
    if pivot <= 0:
        return None
    return Decimal(str((max(bar.high for bar in tail) - min(bar.low for bar in tail)) / pivot * 100))


def _progressive_score(
    contractions: Sequence[VCPContraction],
) -> tuple[Decimal, Decimal | None]:
    if len(contractions) < 2:
        return Decimal("0"), None
    pairs = list(zip(contractions, contractions[1:]))
    smaller = sum(later.depth_pct < earlier.depth_pct for earlier, later in pairs)
    ratio = Decimal(smaller) / Decimal(len(pairs))
    return ratio * Decimal("30"), ratio


def _structure_score(
    contractions: Sequence[VCPContraction],
) -> tuple[Decimal, Decimal | None]:
    if not 2 <= len(contractions) <= 4:
        return Decimal("0"), None
    higher_lows = sum(
        later.trough_price > earlier.trough_price
        for earlier, later in zip(contractions, contractions[1:])
    )
    ratio = Decimal(higher_lows) / Decimal(len(contractions) - 1)
    return Decimal("5") + ratio * Decimal("5"), ratio


def _prior_trend_score(advance_pct: Decimal | None) -> Decimal:
    if advance_pct is None or advance_pct < Decimal("30"):
        return Decimal("0")
    strength = _clamp((advance_pct - Decimal("30")) / Decimal("30"))
    return Decimal("7.5") + strength * Decimal("7.5")


def _tightness_score(
    range_pct: Decimal,
    pivot_distance_pct: Decimal,
    configuration: VCPConfiguration,
) -> Decimal:
    range_score = _clamp(
        Decimal("1")
        - range_pct / configuration.maximum_tight_range_pct
    )
    proximity_score = _clamp(
        Decimal("1")
        - max(Decimal("0"), pivot_distance_pct)
        / configuration.maximum_pivot_distance_pct
    )
    return range_score * proximity_score * Decimal("20")


def _pivot(
    bars: Sequence[DailyBar],
    contractions: Sequence[VCPContraction],
) -> tuple[Decimal | None, date | None]:
    if not 2 <= len(contractions) <= 4:
        return None, None
    final = bars[-10:]
    bar = max(final, key=lambda item: item.high)
    return Decimal(str(bar.high)), bar.timestamp.date()


def _not_detected_explanation(
    advance_pct: Decimal | None,
    contractions: Sequence[VCPContraction],
    volume_ratio: Decimal | None,
    tight_range_pct: Decimal | None,
    pivot_distance_pct: Decimal | None,
) -> str:
    failures: list[str] = []
    if advance_pct is None or advance_pct < Decimal("30"):
        failures.append("prior advance below 30%")
    if not 2 <= len(contractions) <= 4:
        failures.append("contraction count outside 2-4")
    if len(contractions) >= 2:
        pairs = list(zip(contractions, contractions[1:]))
        smaller_count = sum(
            later.depth_pct < earlier.depth_pct
            for earlier, later in pairs
        )
        required = max(1, math.ceil(len(pairs) / 2))
    else:
        smaller_count = 0
        required = 1
    if len(contractions) >= 2 and smaller_count < required:
        failures.append("contractions are not progressively shallower")
    if volume_ratio is None or volume_ratio >= Decimal("1"):
        failures.append("volume did not contract or is unavailable")
    if tight_range_pct is None or tight_range_pct > Decimal("8"):
        failures.append("final price range is not sufficiently tight")
    if pivot_distance_pct is None or not (
        Decimal("-1") <= pivot_distance_pct <= Decimal("5")
    ):
        failures.append("close is not within the configured pivot zone")
    return "VCP not detected: " + "; ".join(failures or ["heuristic conditions were not met"]) + "."


def _indeterminate(symbol: str, reason: str) -> VCPResult:
    measurements = (
        VCPMeasurement(
            "progressively_smaller_contractions",
            None,
            None,
            Decimal("30"),
            reason,
        ),
        VCPMeasurement("volume_contraction", None, None, Decimal("25"), reason),
        VCPMeasurement("tightness_near_pivot", None, None, Decimal("20"), reason),
        VCPMeasurement("prior_uptrend_quality", None, None, Decimal("15"), reason),
        VCPMeasurement("consolidation_structure", None, None, Decimal("10"), reason),
    )
    return VCPResult(
        symbol=symbol,
        status=VCPStatus.INDETERMINATE,
        confidence=None,
        pivot_price=None,
        pivot_date=None,
        prior_advance_pct=None,
        contractions=(),
        measurements=measurements,
        explanation=reason,
    )


def _valid_bar(bar: DailyBar) -> bool:
    values = (bar.open, bar.high, bar.low, bar.close, bar.volume)
    return (
        all(math.isfinite(float(value)) for value in values)
        and bar.low > 0
        and bar.high >= max(bar.open, bar.low, bar.close)
        and bar.low <= min(bar.open, bar.close)
        and bar.volume >= 0
    )


def _clamp(value: Decimal) -> Decimal:
    return min(Decimal("1"), max(Decimal("0"), value))
