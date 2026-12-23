"""Deterministic, read-only trade construction and portfolio risk primitives."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_DOWN
from enum import StrEnum
import math
from typing import Sequence

from swing_trader.data.historical_bars import DailyBar

from swing_trader.analysis.market_regime import MarketRegimeAssessment, Regime


class EntryStrategy(StrEnum):
    BREAKOUT = "BREAKOUT"
    PULLBACK = "PULLBACK"


class SignalStatus(StrEnum):
    DEVELOPING = "DEVELOPING"
    CONFIRMED = "CONFIRMED"
    REJECTED = "REJECTED"
    INDETERMINATE = "INDETERMINATE"
    EXPIRED = "EXPIRED"


@dataclass(frozen=True)
class EntryEvidence:
    symbol: str
    strategy: EntryStrategy
    observed_at: datetime
    entry_price: Decimal
    trigger_price: Decimal
    structure_low: Decimal | None
    atr_14: Decimal | None
    average_volume_50: Decimal | None
    signal_volume: Decimal | None
    completed_candle: bool
    qualified: bool
    source: str
    source_id: str


@dataclass(frozen=True)
class AccountSnapshot:
    observed_at: datetime
    equity: Decimal
    buying_power: Decimal
    positions: int
    pending_entries: int
    industry_counts: tuple[tuple[str, int], ...]
    portfolio_data_valid: bool


@dataclass(frozen=True)
class Proposal:
    symbol: str
    strategy: EntryStrategy
    signal_status: SignalStatus
    actionable: bool
    entry: Decimal | None
    stop: Decimal | None
    quantity_requested: Decimal
    quantity_approved: Decimal
    risk_budget: Decimal
    planned_risk: Decimal
    target_2r: Decimal | None
    target_3r: Decimal | None
    exit_2r_quantity: Decimal
    exit_3r_quantity: Decimal
    trailing_quantity: Decimal
    gates: tuple[tuple[str, bool, str], ...]
    reasons: tuple[str, ...]
    decision_at: datetime
    hypothetical_only: bool = True


@dataclass(frozen=True)
class ConstructionPolicy:
    atr_buffer_multiple: Decimal = Decimal("0.5")
    breakout_extension_pct: Decimal = Decimal("5")
    pullback_extension_pct: Decimal = Decimal("2")
    estimated_cost_per_share: Decimal = Decimal("0.02")
    slippage_per_share: Decimal = Decimal("0.03")
    max_positions: int = 8
    max_per_industry: int = 2
    max_portfolio_risk_pct: Decimal | None = None
    max_capital_exposure_pct: Decimal | None = None
    minimum_portfolio_risk_policy_configured: bool = False


class TradeProposalService:
    """Construct a hypothetical proposal; never contacts a broker."""
    def __init__(self, policy: ConstructionPolicy = ConstructionPolicy()) -> None:
        self.policy = policy

    def propose(self, evidence: EntryEvidence, regime: MarketRegimeAssessment,
                account: AccountSnapshot, *, industry: str | None,
                fundamental_pass: bool, trend_pass: bool, relative_strength_pass: bool,
                score: Decimal | None, earnings_clear: bool | None,
                other_gates_valid: bool = True, universe_pass: bool = True,
                portfolio_risk_clear: bool = False, duplicate_entry: bool = False,
                minimum_reward_risk: Decimal | None = None,
                risk_capacity: Decimal | None = None,
                capital_capacity: Decimal | None = None) -> Proposal:
        gates: list[tuple[str, bool, str]] = []
        reasons: list[str] = []
        daily = evidence.completed_candle
        volume_ratio = (evidence.signal_volume / evidence.average_volume_50
                        if evidence.signal_volume is not None and evidence.average_volume_50
                        and evidence.average_volume_50 > 0 else None)
        volume_ok = volume_ratio is not None and volume_ratio >= Decimal("1.2")
        extension_limit = self.policy.breakout_extension_pct if evidence.strategy is EntryStrategy.BREAKOUT else self.policy.pullback_extension_pct
        extension = (evidence.entry_price - evidence.trigger_price) / evidence.trigger_price * 100 if evidence.trigger_price > 0 else Decimal("Infinity")
        structure_ok = evidence.structure_low is not None and evidence.atr_14 is not None and evidence.atr_14 > 0
        signal_ok = evidence.qualified and daily and volume_ok and extension <= extension_limit and structure_ok
        gates.extend((("universe", universe_pass, "Universe eligibility must pass."),
                      ("qualified", evidence.qualified, "Existing candidate qualification required."),
                      ("completed_candle", daily, "Daily confirmation requires a completed candle."),
                      ("volume", volume_ok, "Requires at least 20% above 50-day average volume."),
                      ("extension", extension <= extension_limit, f"Extension {extension:.2f}% <= {extension_limit}% required."),
                      ("technical_structure", structure_ok, "Valid structure and ATR required."),
                      ("fundamental", fundamental_pass, "Fundamental screen must pass."),
                      ("trend", trend_pass, "Trend Template must pass."),
                      ("relative_strength", relative_strength_pass, "Relative strength gate must pass."),
                      ("score", score is not None and score >= 75, "Complete technical score >=75 required."),
                      ("regime", regime.classification in (Regime.FAVORABLE, Regime.CAUTIOUS), "Regime must permit nonzero risk."),
                      ("earnings", earnings_clear is True, "Verified earnings clearance required."),
                      ("account", account.portfolio_data_valid and account.equity > 0 and account.buying_power > 0, "Valid account and portfolio snapshot required."),
                      ("portfolio", account.positions + account.pending_entries < self.policy.max_positions and industry is not None and dict(account.industry_counts).get(industry, 0) < self.policy.max_per_industry, "Position and industry limits required."),
                      ("portfolio_risk", portfolio_risk_clear and self.policy.minimum_portfolio_risk_policy_configured, "Portfolio risk policy and assessment must be complete and clear."),
                      ("duplicate", not duplicate_entry, "Duplicate or conflicting instrument entry is prohibited."),
                      ("other", other_gates_valid, "System and data health must pass.")))
        entry = evidence.entry_price
        stop = (evidence.structure_low - self.policy.atr_buffer_multiple * evidence.atr_14) if structure_ok else None
        stop_ok = bool(entry.is_finite() and entry > 0 and stop and stop.is_finite() and stop > 0 and stop < entry)
        gates.append(("stop", stop_ok, "Technical stop must be positive and below entry."))
        budget = account.equity * regime.permitted_risk_pct / Decimal("100") if account.equity > 0 else Decimal("0")
        if risk_capacity is not None:
            budget = min(budget, max(Decimal("0"), risk_capacity))
        per_share = entry - stop + self.policy.estimated_cost_per_share + self.policy.slippage_per_share if stop_ok else Decimal("0")
        requested = (budget / per_share).to_integral_value(rounding=ROUND_DOWN) if per_share > 0 else Decimal("0")
        buying_power = account.buying_power
        if capital_capacity is not None:
            buying_power = min(buying_power, max(Decimal("0"), capital_capacity))
        approved = min(requested, (buying_power / entry).to_integral_value(rounding=ROUND_DOWN)) if entry > 0 else Decimal("0")
        risk = approved * per_share
        size_ok = budget > 0 and approved >= 1 and risk <= budget
        gates.append(("sizing", size_ok, "Whole-share sizing must fit regime and aggregate risk, cash, and capital limits."))
        if minimum_reward_risk is not None and stop_ok:
            gates.append(("reward_risk", Decimal("2") >= minimum_reward_risk, "Mechanical 2R target must meet configured minimum reward/risk."))
        ok = all(passed for _, passed, _ in gates)
        if not ok:
            reasons.extend(message for _, passed, message in gates if not passed)
        status = SignalStatus.CONFIRMED if signal_ok else SignalStatus.INDETERMINATE if not daily or volume_ratio is None else SignalStatus.REJECTED
        distance = entry - stop if stop_ok else Decimal("0")
        q2 = (approved / 3).to_integral_value(rounding=ROUND_DOWN)
        q3 = min(q2, approved - q2)
        qtrail = approved - q2 - q3
        return Proposal(evidence.symbol, evidence.strategy, status, ok, entry, stop, requested, approved,
                        budget, risk, entry + 2 * distance if stop_ok else None,
                        entry + 3 * distance if stop_ok else None, q2, q3, qtrail,
                        tuple(gates), tuple(reasons), evidence.observed_at)


@dataclass(frozen=True)
class DetectedSignal:
    status: SignalStatus
    evidence: EntryEvidence | None
    reasons: tuple[str, ...]
    trigger: Decimal | None
    invalidation: Decimal | None


@dataclass(frozen=True)
class EntryDetectionPolicy:
    breakout_extension_pct: Decimal = Decimal("5")
    pullback_extension_pct: Decimal = Decimal("2")
    support_proximity_pct: Decimal = Decimal("1.5")
    selling_volume_ratio_max: Decimal = Decimal("0.8")
    recovery_volume_ratio_min: Decimal = Decimal("1.0")
    swing_left: int = 2
    swing_right: int = 2
    signal_max_age_sessions: int = 3


class EntrySignalEngine:
    """Detect signals solely from supplied completed bars, with causal swing points."""
    def __init__(self, policy: EntryDetectionPolicy = EntryDetectionPolicy()) -> None:
        self.policy = policy

    def detect_breakout(self, bars: Sequence[DailyBar], *, qualified: bool, atr_14: Decimal | None,
                        average_volume_50: Decimal | None, pivot: Decimal | None = None) -> DetectedSignal:
        ordered = self._bars(bars)
        if len(ordered) < 3 or not qualified or atr_14 is None or average_volume_50 is None or average_volume_50 <= 0:
            return DetectedSignal(SignalStatus.INDETERMINATE, None, ("Insufficient qualified completed-bar or volume/ATR inputs.",), pivot, None)
        current = ordered[-1]
        prior = ordered[:-1]
        # Pivot comes from prior completed candles only; current candle cannot define its own breakout.
        prior_resistance = Decimal(str(max(bar.high for bar in prior[-20:])))
        # The scan's VCP pivot is measured from its as-of window, which includes
        # the current completed candle. If that candle made a new intraday high,
        # the close cannot causally have crossed the resulting pivot. In that
        # case use resistance observed before the signal candle.
        resistance = pivot if pivot is not None and pivot <= prior_resistance else prior_resistance
        close, vol = Decimal(str(current.close)), Decimal(str(current.volume))
        ratio = vol / average_volume_50
        if close <= resistance:
            return DetectedSignal(SignalStatus.DEVELOPING, None, ("Resistance has not been crossed by a completed close.",), resistance, None)
        if ratio < Decimal("1.2"):
            return DetectedSignal(SignalStatus.REJECTED, None, ("Breakout volume is below moderate confirmation (1.2x average).",), resistance, Decimal(str(min(bar.low for bar in prior[-10:]))))
        extension = (close - resistance) / resistance * 100
        low = Decimal(str(min(bar.low for bar in prior[-10:])))
        if extension > self.policy.breakout_extension_pct:
            return DetectedSignal(SignalStatus.REJECTED, None, ("Breakout close is beyond the extension limit.",), resistance, low)
        evidence = EntryEvidence(current.symbol, EntryStrategy.BREAKOUT, current.timestamp, close, resistance, low,
            atr_14, average_volume_50, vol, True, True, "completed_daily_bars", current.timestamp.isoformat())
        return DetectedSignal(SignalStatus.CONFIRMED, evidence, (f"Close crossed prior resistance; volume {ratio:.2f}x average.",), resistance, low)

    def detect_pullback(self, bars: Sequence[DailyBar], *, qualified: bool, sma10: Decimal | None,
                        sma20: Decimal | None, atr_14: Decimal | None, average_volume_50: Decimal | None) -> DetectedSignal:
        ordered = self._bars(bars)
        if len(ordered) < 6 or not qualified or sma10 is None or sma20 is None or atr_14 is None or average_volume_50 is None or average_volume_50 <= 0:
            return DetectedSignal(SignalStatus.INDETERMINATE, None, ("Insufficient completed-bar pullback inputs.",), None, None)
        previous, current = ordered[-2], ordered[-1]
        support_candidates = [sma10, sma20]
        support_candidates += [Decimal(str(p.low)) for p in self.confirmed_swing_lows(ordered[:-1])]
        close_prev, close = Decimal(str(previous.close)), Decimal(str(current.close))
        support = min(support_candidates, key=lambda s: abs(close_prev - s) / s)
        distance = abs(Decimal(str(previous.low)) - support) / support * 100
        if distance > self.policy.support_proximity_pct:
            return DetectedSignal(SignalStatus.DEVELOPING, None, ("No prior candle approached configured support proximity.",), support, None)
        pullback_volume = Decimal(str(previous.volume)) / average_volume_50
        recovery_volume = Decimal(str(current.volume)) / average_volume_50
        if close <= Decimal(str(previous.high)) or close <= support:
            return DetectedSignal(SignalStatus.DEVELOPING, None, ("Bullish recovery close above prior high/support not established.",), Decimal(str(previous.high)), Decimal(str(previous.low)))
        if pullback_volume > self.policy.selling_volume_ratio_max:
            return DetectedSignal(SignalStatus.REJECTED, None, ("Selling volume did not contract during pullback.",), Decimal(str(previous.high)), Decimal(str(previous.low)))
        if recovery_volume < self.policy.recovery_volume_ratio_min:
            return DetectedSignal(SignalStatus.REJECTED, None, ("Recovery volume did not reach the configured threshold.",), Decimal(str(previous.high)), Decimal(str(previous.low)))
        trigger = Decimal(str(previous.high))
        if (close - trigger) / trigger * 100 > self.policy.pullback_extension_pct:
            return DetectedSignal(SignalStatus.REJECTED, None, ("Recovery entry exceeds extension limit.",), trigger, Decimal(str(previous.low)))
        evidence = EntryEvidence(current.symbol, EntryStrategy.PULLBACK, current.timestamp, close, trigger,
            Decimal(str(previous.low)), atr_14, average_volume_50, Decimal(str(current.volume)), True, True,
            "completed_daily_bars", current.timestamp.isoformat())
        return DetectedSignal(SignalStatus.CONFIRMED, evidence, ("Support recovery confirmed on completed candle.",), trigger, Decimal(str(previous.low)))

    def confirmed_swing_lows(self, bars: Sequence[DailyBar]) -> tuple[DailyBar, ...]:
        ordered = self._bars(bars)
        left, right = self.policy.swing_left, self.policy.swing_right
        found = []
        for i in range(left, len(ordered) - right):
            low = ordered[i].low
            if all(low < ordered[j].low for j in range(i-left, i)) and all(low <= ordered[j].low for j in range(i+1, i+right+1)):
                found.append(ordered[i])
        return tuple(found)

    @staticmethod
    def _bars(bars: Sequence[DailyBar]) -> tuple[DailyBar, ...]:
        valid = [bar for bar in bars if bar.timestamp.tzinfo is not None and bar.timestamp.utcoffset() is not None]
        valid.sort(key=lambda bar: bar.timestamp)
        return tuple(valid)
