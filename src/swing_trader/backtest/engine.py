"""Deterministic daily-bar execution simulation for supplied hypothetical proposals."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
from enum import StrEnum
import hashlib
import json
import sqlite3
from typing import Mapping, Sequence
from zoneinfo import ZoneInfo
import exchange_calendars as xcals

from swing_trader.analysis.market_regime import MarketRegimeAssessment
from swing_trader.analysis.models import CompanyIdentifier
from swing_trader.analysis.pipeline import StockAnalysisPipeline
from swing_trader.data.historical_bars import DailyBar, HistoricalDataConfiguration
from swing_trader.indicators.technical import TechnicalIndicatorEngine
from swing_trader.risk.portfolio import (
    EarningsRecord, PortfolioPolicy, PortfolioRiskAssessment, PortfolioRiskEngine,
    PortfolioRiskState, SQLitePortfolioRiskState,
)
from swing_trader.risk.position_management import (
    ExecutionEvent, IntentionType, Position, PositionManager, PositionStatus,
)
from swing_trader.risk.trade_construction import (
    AccountSnapshot, EntryStrategy, Proposal,
)
from swing_trader.risk.workflow import CandidateTradeWorkflow
from swing_trader.universe.models import SecurityClassification

UTC = timezone.utc
NEW_YORK = ZoneInfo("America/New_York")


class AmbiguityPolicy(StrEnum):
    ADVERSE_FIRST = "ADVERSE_FIRST"


@dataclass(frozen=True)
class BacktestPolicy:
    initial_equity: Decimal = Decimal("10000")
    slippage_bps: Decimal = Decimal("10")
    commission_per_share: Decimal = Decimal("0.005")
    max_participation: Decimal = Decimal("0.05")
    order_expiration_sessions: int = 3
    ambiguity_policy: AmbiguityPolicy = AmbiguityPolicy.ADVERSE_FIRST
    data_mode: str = "RESEARCH"
    strict_pit: bool = False
    dataset_id: str = "supplied"

    def __post_init__(self) -> None:
        if self.initial_equity <= 0 or not self.initial_equity.is_finite():
            raise ValueError("initial_equity must be finite and positive")
        if self.slippage_bps < 0 or not self.slippage_bps.is_finite():
            raise ValueError("slippage_bps must be finite and nonnegative")
        if self.commission_per_share < 0 or not self.commission_per_share.is_finite():
            raise ValueError("commission_per_share must be finite and nonnegative")
        if not Decimal("0") < self.max_participation <= Decimal("1"):
            raise ValueError("max_participation must be in (0, 1]")
        if self.order_expiration_sessions < 1:
            raise ValueError("order_expiration_sessions must be positive")


@dataclass(frozen=True)
class SimOrder:
    order_id: str
    symbol: str
    kind: str
    side: str
    quantity: Decimal
    limit_price: Decimal | None
    stop_price: Decimal | None
    submitted_session: date
    expires_after: int
    proposal_id: str
    status: str = "OPEN"
    filled_quantity: Decimal = Decimal("0")
    reason: str = ""


@dataclass(frozen=True)
class SimFill:
    order_id: str
    symbol: str
    session: date
    side: str
    quantity: Decimal
    price: Decimal
    costs: Decimal
    reason: str
    position_id: str | None = None


@dataclass(frozen=True)
class BacktestMetrics:
    starting_equity: Decimal
    ending_equity: Decimal
    total_return_pct: Decimal
    annualized_return_pct: Decimal | None
    max_drawdown_pct: Decimal
    completed_trades: int
    win_rate_pct: Decimal | None
    average_winner: Decimal | None
    average_loser: Decimal | None
    profit_factor: Decimal | None
    expectancy: Decimal | None
    total_costs: Decimal
    open_positions: int
    benchmark_return_pct: Decimal | None = None
    benchmark_max_drawdown_pct: Decimal | None = None
    excess_return_pct: Decimal | None = None
    average_holding_sessions: Decimal | None = None
    expectancy_r: Decimal | None = None
    average_capital_exposure_pct: Decimal | None = None
    maximum_capital_exposure_pct: Decimal | None = None
    trades_per_year: Decimal | None = None


@dataclass(frozen=True)
class BacktestProposal:
    proposal: Proposal
    proposal_id: str
    regime: str | None = None
    vcp_confidence: Decimal | None = None
    industry: str | None = None
    rs_percentile: Decimal | None = None


@dataclass(frozen=True)
class BacktestTrade:
    position_id: str
    proposal_id: str
    symbol: str
    strategy: str
    regime: str | None
    vcp_confidence: Decimal | None
    entry_session: date
    exit_session: date | None
    quantity: Decimal
    average_entry: Decimal
    average_exit: Decimal | None
    realized_net_pnl: Decimal
    remaining_quantity: Decimal
    current_mark: Decimal | None
    unrealized_pnl: Decimal
    net_mark_to_market_pnl: Decimal
    initial_risk: Decimal | None
    realized_r: Decimal | None
    holding_sessions: int | None
    costs: Decimal
    rs_percentile: Decimal | None = None


@dataclass(frozen=True)
class BacktestAttribution:
    dimension: str
    category: str
    trades: int
    wins: int
    net_pnl: Decimal
    average_r: Decimal | None


@dataclass(frozen=True)
class BacktestSessionServices:
    """As-of services and records needed to make one historical session decision."""
    scanner: StockAnalysisPipeline
    workflow: CandidateTradeWorkflow
    watchlist: tuple[str, ...]
    classifications: Mapping[str, SecurityClassification]
    company_identifiers: Mapping[str, CompanyIdentifier]
    regime: MarketRegimeAssessment
    earnings: tuple[EarningsRecord, ...]
    strategies: tuple[EntryStrategy, ...] = (EntryStrategy.BREAKOUT,)


@dataclass(frozen=True)
class BacktestDecisionState:
    session: date
    equity: Decimal
    cash: Decimal
    open_positions: tuple[Position, ...]
    pending_entries: tuple[BacktestProposal, ...]
    portfolio: PortfolioRiskAssessment
    capital_by_symbol: Mapping[str, Decimal]
    industry_counts: Mapping[str, int]
    reserved_cash: Decimal = Decimal("0")


@dataclass(frozen=True)
class BacktestTrailEvidence:
    rs_percentile: Decimal | None
    sma10: Decimal | None
    sma20: Decimal | None
    confirmed_swing_low: Decimal | None


@dataclass(frozen=True)
class BacktestDecisionBatch:
    proposals: tuple[BacktestProposal, ...] = ()
    trailing: Mapping[str, BacktestTrailEvidence] = field(default_factory=dict)
    scan_result: BacktestSessionResult | None = None


@dataclass(frozen=True)
class BacktestSessionResult:
    session: date
    scan_id: str
    candidate_count: int
    qualified_count: int
    proposal_count: int
    actionable_count: int
    rejections: tuple[str, ...]


@dataclass(frozen=True)
class BacktestRun:
    run_id: str
    start: date
    end: date
    policy: BacktestPolicy
    equity_curve: tuple[tuple[date, Decimal], ...]
    orders: tuple[SimOrder, ...]
    fills: tuple[SimFill, ...]
    positions: tuple[Position, ...]
    rejected: tuple[str, ...]
    ambiguities: tuple[str, ...]
    metrics: BacktestMetrics
    data_quality: tuple[str, ...]
    benchmark_curve: tuple[tuple[date, Decimal], ...] = ()
    proposals: tuple[BacktestProposal, ...] = ()
    trades: tuple[BacktestTrade, ...] = ()
    attribution: tuple[BacktestAttribution, ...] = ()
    risk_events: tuple[tuple[date, str], ...] = ()
    risk_states: tuple[PortfolioRiskState, ...] = ()
    scans: tuple[BacktestSessionResult, ...] = ()
    input_hash: str = ""
    market_regime_configurations: tuple[str, ...] = ()


class HistoricalBacktester:
    def __init__(self, policy: BacktestPolicy = BacktestPolicy(), manager: PositionManager | None = None):
        if policy.initial_equity <= 0 or policy.max_participation <= 0 or policy.max_participation > 1:
            raise ValueError("invalid simulation account or participation policy")
        self.policy, self.manager = policy, manager or PositionManager()
        self.calendar = xcals.get_calendar("XNYS")

    def run(self, bars: Sequence[DailyBar], proposals: Sequence[Proposal], *,
            start: date, end: date, dataset_point_in_time_verified: bool = False,
            portfolio_policy: PortfolioPolicy | None = None,
            risk_state_store: SQLitePortfolioRiskState | None = None) -> BacktestRun:
        wrapped = tuple(BacktestProposal(item, f"supplied:{index}:{item.symbol}")
                        for index, item in enumerate(proposals))
        return self._simulate(bars, wrapped, start=start, end=end,
            dataset_point_in_time_verified=dataset_point_in_time_verified,
            portfolio_policy=portfolio_policy, risk_state_store=risk_state_store)

    def run_integrated(self, bars: Sequence[DailyBar], *, start: date, end: date,
                       session_services: Mapping[date, BacktestSessionServices],
                       candle_repository, data_configuration: HistoricalDataConfiguration,
                       portfolio_policy: PortfolioPolicy,
                       risk_state_store: SQLitePortfolioRiskState | None = None,
                       dataset_point_in_time_verified: bool = False) -> BacktestRun:
        """Run the real as-of scanner and candidate proposal workflow each session."""
        if (portfolio_policy.max_aggregate_risk_pct is None or
                portfolio_policy.max_capital_exposure_pct is None or
                portfolio_policy.max_single_position_capital_pct is None):
            raise ValueError("integrated research runs require explicit aggregate-risk, capital, and single-position limits")
        if data_configuration.adjustment != "split":
            raise ValueError("backtest strategy inputs must use split-adjusted daily candles")
        regime_configurations = {service.regime.reference_configuration for service in session_services.values()}
        if len(regime_configurations) > 1:
            raise ValueError("one backtest run must use one explicit market-regime configuration; run alternatives separately")
        if "sip_proxy_research" in regime_configurations and data_configuration.feed.lower() != "sip":
            raise ValueError("sip_proxy_research backtests require SIP-bound candle data")
        sessions = tuple(x.date() for x in self.calendar.sessions_in_range(start.isoformat(), end.isoformat()))
        if any(day not in session_services for day in sessions):
            missing = tuple(day.isoformat() for day in sessions if day not in session_services)
            raise ValueError("historical decision inputs are missing for XNYS sessions: " + ", ".join(missing))
        candle_repository.upsert_many(bars, configuration=data_configuration, source="historical_backtest_fixture")
        for day, services in session_services.items():
            if services.scanner.candle_repository is not candle_repository:
                raise ValueError(f"scanner for {day} is not wired to the backtest candle repository")

        session_results: list[BacktestSessionResult] = []
        decision_delay = timedelta(seconds=data_configuration.availability_delay_seconds or 0)

        def decide(state: BacktestDecisionState) -> BacktestDecisionBatch:
            services = session_services[state.session]
            close_at = self.calendar.session_close(state.session.isoformat()).to_pydatetime()
            decision_at = close_at + decision_delay
            if services.regime.as_of.astimezone(UTC) > decision_at:
                raise ValueError(f"market regime for {state.session} contains future information")
            scan = services.scanner.scan(as_of=decision_at, observed_at=decision_at,
                watchlist=services.watchlist,
                classifications=services.classifications, company_identifiers=services.company_identifiers,
                market_regime_assessment=services.regime)
            candidates = scan.candidates
            indicator_batch = TechnicalIndicatorEngine(services.scanner.candle_repository,
                now_provider=lambda: decision_at).calculate(
                    tuple(dict.fromkeys((*services.watchlist, *(p.symbol for p in state.open_positions)))),
                    as_of=state.session, availability_as_of=decision_at)
            proposals: list[BacktestProposal] = []
            trailing: dict[str, BacktestTrailEvidence] = {}
            local_reserved_risk = Decimal("0")
            local_reserved_capital = Decimal("0")
            local_reserved_cash = Decimal("0")
            local_count = len(state.pending_entries)
            local_industries = dict(state.industry_counts)
            local_capital_by_symbol = dict(state.capital_by_symbol)
            reserved_symbols = {item.proposal.symbol.upper() for item in state.pending_entries}
            reserved_symbols.update(position.symbol.upper() for position in state.open_positions)
            rejections: list[str] = []
            for candidate in candidates:
                snapshot = indicator_batch.results.get(candidate.symbol)
                if snapshot is None:
                    rejections.append(f"{candidate.symbol}: no as-of indicator snapshot")
                    continue
                if candidate.symbol in {p.symbol for p in state.open_positions}:
                    swing_lows = services.workflow.entries.confirmed_swing_lows(
                        tuple(b for b in scan.input_bars if b.symbol.upper() == candidate.symbol.upper()))
                    trailing[candidate.symbol] = BacktestTrailEvidence(
                        candidate.relative_strength.percentile,
                        _indicator_decimal(snapshot.sma.get(10).value if snapshot.sma.get(10) else None),
                        _indicator_decimal(snapshot.sma.get(20).value if snapshot.sma.get(20) else None),
                        Decimal(str(swing_lows[-1].low)) if swing_lows else None)
                for strategy in services.strategies:
                    risk_capacity = max(Decimal("0"), (state.portfolio.risk_capacity or Decimal("0")) - local_reserved_risk)
                    capital_capacity = max(Decimal("0"), (state.portfolio.capital_capacity or Decimal("0")) - local_reserved_capital)
                    single_limit = state.equity * portfolio_policy.max_single_position_capital_pct / Decimal("100")
                    capital_capacity = min(capital_capacity,
                        max(Decimal("0"), single_limit - local_capital_by_symbol.get(candidate.symbol, Decimal("0"))))
                    available_cash = max(Decimal("0"), state.cash - state.reserved_cash - local_reserved_cash)
                    industry_counts = tuple(sorted(local_industries.items()))
                    account = AccountSnapshot(decision_at, state.equity, available_cash,
                        len(state.open_positions), local_count, industry_counts, True)
                    workflow_result = services.workflow.propose(scan, candidate,
                        regime=services.regime, account=account, earnings=services.earnings,
                        portfolio=state.portfolio, strategy=strategy,
                        sma10=_indicator_decimal(snapshot.sma.get(10).value if snapshot.sma.get(10) else None),
                        sma20=_indicator_decimal(snapshot.sma.get(20).value if snapshot.sma.get(20) else None),
                        average_volume_50=_indicator_decimal(snapshot.average_daily_volume_50.value),
                        atr_14=_indicator_decimal(snapshot.atr_14.value),
                        risk_capacity=risk_capacity, capital_capacity=capital_capacity,
                        duplicate_entry=candidate.symbol.upper() in reserved_symbols)
                    proposal = workflow_result.proposal
                    wrapped = BacktestProposal(proposal, workflow_result.proposal_id,
                        services.regime.classification.value, candidate.vcp.confidence,
                        candidate.classification.industry if candidate.classification else None,
                        candidate.relative_strength.percentile)
                    proposals.append(wrapped)
                    if proposal.actionable:
                        local_reserved_risk += proposal.planned_risk
                        notional = (proposal.entry or Decimal("0")) * proposal.quantity_approved
                        local_reserved_capital += notional
                        local_reserved_cash += notional
                        local_count += 1
                        local_capital_by_symbol[candidate.symbol] = local_capital_by_symbol.get(candidate.symbol, Decimal("0")) + notional
                        if wrapped.industry:
                            local_industries[wrapped.industry] = local_industries.get(wrapped.industry, 0) + 1
                        reserved_symbols.add(candidate.symbol.upper())
                    else:
                        rejections.extend(f"{candidate.symbol}/{strategy.value}: {reason}" for reason in proposal.reasons)
            result = BacktestSessionResult(state.session, scan.scan_id, len(candidates),
                sum(candidate.status.value == "QUALIFIED" for candidate in candidates), len(proposals),
                sum(item.proposal.actionable for item in proposals), tuple(rejections))
            session_results.append(result)
            return BacktestDecisionBatch(tuple(proposals), trailing, result)

        run = self._simulate(bars, (), start=start, end=end,
            dataset_point_in_time_verified=dataset_point_in_time_verified,
            decision_provider=decide, portfolio_policy=portfolio_policy,
            risk_state_store=risk_state_store, decision_delay=decision_delay,
            market_regime_configurations=tuple(sorted({service.regime.reference_configuration
                for service in session_services.values()})))
        return replace(run, scans=tuple(session_results))

    def _simulate(self, bars: Sequence[DailyBar], proposals: Sequence[BacktestProposal], *,
                  start: date, end: date, dataset_point_in_time_verified: bool = False,
                  decision_provider=None, portfolio_policy: PortfolioPolicy | None = None,
                  risk_state_store: SQLitePortfolioRiskState | None = None,
                  decision_delay: timedelta = timedelta(0),
                  market_regime_configurations: tuple[str, ...] = ()) -> BacktestRun:
        if start > end:
            raise ValueError("start must precede end")
        if self.policy.strict_pit and not dataset_point_in_time_verified:
            raise ValueError("strict PIT mode requires verified point-in-time datasets")
        quality: list[str] = []
        if decision_delay:
            quality.append(f"Integrated decisions use completed-session inputs only after a {int(decision_delay.total_seconds())}-second configured data-availability delay.")
        if not dataset_point_in_time_verified:
            quality.append("Research mode: historical universe, classifications, fundamentals, earnings, and vendor revisions require supplied point-in-time evidence.")
        labels = self.calendar.sessions_in_range(start.isoformat(), end.isoformat())
        sessions = tuple(label.date() for label in labels)
        close_by_session = {label.date(): self.calendar.session_close(label).to_pydatetime() for label in labels}
        cutoff = close_by_session[sessions[-1]] + decision_delay if sessions else datetime.combine(end, time.min, UTC)
        session_set = set(sessions)
        by_symbol: dict[str, dict[date, DailyBar]] = {}
        invalid_candle_keys: set[tuple[str, date]] = set()
        valid_input: list[DailyBar] = []
        for bar in bars:
            if bar.timestamp.tzinfo is None or bar.timestamp.utcoffset() is None:
                quality.append(f"Rejected timezone-naive candle for {bar.symbol}.")
                continue
            session = bar.timestamp.astimezone(UTC).date()
            if session < start or session > end:
                continue
            if session not in session_set:
                quality.append(f"Rejected non-XNYS session candle {bar.symbol} {session}.")
                continue
            values = (bar.open, bar.high, bar.low, bar.close, bar.volume)
            if not all(Decimal(str(value)).is_finite() for value in values) or bar.low <= 0 or bar.volume < 0 or bar.high < max(bar.open, bar.close) or bar.low > min(bar.open, bar.close):
                quality.append(f"Rejected invalid OHLCV candle {bar.symbol} {session}.")
                continue
            symbol = bar.symbol.strip().upper()
            if (symbol, session) in invalid_candle_keys:
                continue
            if session in by_symbol.setdefault(symbol, {}):
                quality.append(f"Rejected duplicate candle {symbol} {session}.")
                by_symbol[symbol].pop(session, None)
                invalid_candle_keys.add((symbol, session))
                continue
            by_symbol[symbol][session] = bar
            valid_input.append(bar)

        order_list: list[SimOrder] = []
        order_slots: dict[str, int] = {}
        stop_order_ids: dict[str, str] = {}
        fills: list[SimFill] = []
        active: dict[str, Position] = {}
        all_positions: list[Position] = []
        # symbol -> (proposal wrapper, submitted-session index)
        pending: dict[str, tuple[BacktestProposal, int]] = {}
        cash = self.policy.initial_equity
        last_marks: dict[str, Decimal] = {}
        equity_curve: list[tuple[date, Decimal]] = []
        benchmark_curve: list[tuple[date, Decimal]] = []
        exposure_curve: list[Decimal] = []
        ambiguities: list[str] = []
        rejected: list[str] = []
        risk_events: list[tuple[date, str]] = []
        risk_states: list[PortfolioRiskState] = []
        seen_proposals: set[str] = set()
        all_proposals: list[BacktestProposal] = list(proposals)
        proposal_by_id = {item.proposal_id: item for item in proposals}
        static_by_session: dict[date, list[BacktestProposal]] = {}
        for wrapped in proposals:
            decision = wrapped.proposal.decision_at
            if decision.tzinfo is None or decision.utcoffset() is None:
                rejected.append(f"{wrapped.proposal.symbol}: proposal decision timestamp is timezone-naive")
                continue
            instant = decision.astimezone(UTC)
            if instant > cutoff:
                rejected.append(f"{wrapped.proposal.symbol}: proposal decision occurs after the simulation cutoff")
                continue
            static_by_session.setdefault(instant.astimezone(NEW_YORK).date(), []).append(wrapped)

        risk_engine = PortfolioRiskEngine(portfolio_policy, risk_state_store) if portfolio_policy is not None else None
        persisted_state = risk_state_store.load() if risk_state_store is not None else None
        previous_high_water = max(self.policy.initial_equity, persisted_state.high_water_equity if persisted_state else self.policy.initial_equity)
        previous_drawdown_latch = persisted_state.drawdown_latched if persisted_state else False
        previous_manual_review = persisted_state.manual_review_required if persisted_state else False
        previous_equity = self.policy.initial_equity
        decision_results: list[BacktestSessionResult] = []
        for index, session in enumerate(sessions):
            bar_by_day = {symbol: values[session] for symbol, values in by_symbol.items() if session in values}
            for symbol, bar in bar_by_day.items():
                last_marks[symbol] = Decimal(str(bar.close))

            # Existing protective exits and resting profit limits execute from this completed OHLC bar.
            for symbol, position in tuple(active.items()):
                bar = bar_by_day.get(symbol)
                if bar is None or position.remaining_quantity <= 0:
                    continue
                stop_hit = Decimal(str(bar.low)) <= position.current_stop
                targets = tuple(item for item in position.intentions if item.kind is IntentionType.TARGET_LIMIT and bar.high >= float(item.price))
                if stop_hit and targets:
                    ambiguities.append(f"{symbol} {session}: stop and one or more target limits touched; ADVERSE_FIRST applied.")
                if stop_hit:
                    target_intentions = position.intentions
                    stop_fill = min(Decimal(str(bar.open)), position.current_stop) if Decimal(str(bar.open)) <= position.current_stop else position.current_stop
                    price = stop_fill * (Decimal("1") - self.policy.slippage_bps / Decimal("10000"))
                    position, cash = self._sell(position, symbol, position.remaining_quantity, price, session,
                        f"stop-fill:{position.position_id}:{session}", "protective stop-market; opening gap and adverse slippage applied", cash, fills,
                        order_id=stop_order_ids.get(position.position_id))
                    position = replace(position, intentions=())
                    active.pop(symbol, None)
                    all_positions = [position if item.position_id == position.position_id else item for item in all_positions]
                    self._set_order_status(stop_order_ids.get(position.position_id), order_slots, order_list,
                        "FILLED", position.filled_entry_quantity - sum((f.quantity for f in position.exit_fills[:-1]), Decimal("0")), "protective stop triggered")
                    for intent in target_intentions:
                        if intent.kind is IntentionType.TARGET_LIMIT:
                            self._set_order_status(f"exit:{intent.intention_id}", order_slots, order_list,
                                "CANCELLED", Decimal("0"), "protective stop took precedence")
                    if symbol in pending:
                        self._cancel_pending(symbol, pending, order_list, order_slots, rejected, "protective stop closed partially filled entry")
                    continue
                available_exit_qty = (Decimal(str(bar.volume)) * self.policy.max_participation).to_integral_value(rounding=ROUND_DOWN)
                for intention in targets:
                    qty = min(intention.quantity, position.remaining_quantity, available_exit_qty)
                    if qty <= 0:
                        continue
                    limit = intention.price
                    price = max(limit, Decimal(str(bar.open))) if Decimal(str(bar.open)) >= limit else limit
                    position, cash = self._sell(position, symbol, qty, price, session,
                        f"target-fill:{intention.intention_id}:{session}", "target limit fill at limit or better, participation limited", cash, fills,
                        order_id=f"exit:{intention.intention_id}")
                    target_order_id = f"exit:{intention.intention_id}"
                    if target_order_id in order_slots:
                        slot = order_slots[target_order_id]
                        target_order = order_list[slot]
                        filled_qty = target_order.filled_quantity + qty
                        is_filled = filled_qty >= target_order.quantity
                        order_list[slot] = replace(target_order, filled_quantity=filled_qty,
                            status="FILLED" if is_filled else "PARTIALLY_FILLED",
                            reason="target quantity filled" if is_filled else "partial liquidity fill")
                    available_exit_qty -= qty
                    remaining = intention.quantity - qty
                    position = replace(position, intentions=tuple(
                        replace(item, quantity=remaining) if item.intention_id == intention.intention_id and remaining > 0 else item
                        for item in position.intentions if item.intention_id != intention.intention_id or remaining > 0))
                    active[symbol] = position if position.remaining_quantity > 0 else active.get(symbol, position)
                    all_positions = [position if item.position_id == position.position_id else item for item in all_positions]
                    self._sync_stop_order(position, session, order_list, order_slots, stop_order_ids)
                    if position.remaining_quantity <= 0:
                        self._set_order_status(stop_order_ids.get(position.position_id), order_slots,
                            order_list, "CANCELLED", Decimal("0"), "position is closed")
                if position.remaining_quantity <= 0:
                    active.pop(symbol, None)

            opened_today: set[str] = set()
            # Resting entry orders are next-session eligible and cannot use the signal candle.
            for symbol, (wrapped, submitted_index) in tuple(pending.items()):
                if index <= submitted_index:
                    continue
                proposal = wrapped.proposal
                bar = bar_by_day.get(symbol)
                last_chance = index - submitted_index == self.policy.order_expiration_sessions
                if bar is None:
                    if index - submitted_index > self.policy.order_expiration_sessions:
                        self._finalize_partial_entry(symbol, session, active, all_positions,
                            close_by_session, order_list, order_slots, stop_order_ids)
                        self._cancel_pending(symbol, pending, order_list, order_slots, rejected, "entry expired without eligible candle")
                    continue
                entry = proposal.entry
                if entry is None:
                    self._cancel_pending(symbol, pending, order_list, order_slots, rejected, "entry proposal lacks a limit price")
                    continue
                order_id = f"entry:{wrapped.proposal_id}"
                if bar.low <= float(entry):
                    existing = active.get(symbol)
                    already_filled = existing.filled_entry_quantity if existing else Decimal("0")
                    remaining = max(Decimal("0"), proposal.quantity_approved - already_filled)
                    reservation_others = sum((max(Decimal("0"), other.proposal.quantity_approved - (active.get(other_symbol).filled_entry_quantity if active.get(other_symbol) else Decimal("0"))) * (other.proposal.entry or Decimal("0")) for other_symbol, (other, _) in pending.items() if other_symbol != symbol), Decimal("0"))
                    available_cash = max(Decimal("0"), cash - reservation_others)
                    capacity = (Decimal(str(bar.volume)) * self.policy.max_participation).to_integral_value(rounding=ROUND_DOWN)
                    unit_cash = entry + self.policy.commission_per_share
                    quantity = min(remaining, capacity, (available_cash / unit_cash).to_integral_value(rounding=ROUND_DOWN))
                    if quantity > 0:
                        price = min(entry, Decimal(str(bar.open))) * (Decimal("1") + self.policy.slippage_bps / Decimal("10000"))
                        price = min(price, entry)
                        cost = quantity * self.policy.commission_per_share
                        position = existing or self.manager.from_proposal(wrapped.proposal_id, proposal)
                        event_id = f"{order_id}:fill:{session}"
                        event = ExecutionEvent(event_id, close_by_session[session], "BUY", quantity, price, cost)
                        position = self.manager.apply_fill(position, event,
                            finalize_entry=already_filled + quantity >= proposal.quantity_approved)
                        cash -= quantity * price + cost
                        if position.entry_risk_finalized and not position.intentions:
                            position = replace(position, intentions=self.manager.targets(position, close_by_session[session]))
                        active[symbol] = position
                        if existing is None:
                            all_positions.append(position)
                        else:
                            all_positions = [position if item.position_id == position.position_id else item for item in all_positions]
                        opened_today.add(symbol)
                        fills.append(SimFill(order_id, symbol, session, "BUY", quantity, price, cost,
                            "next-session limit fill; participation and reserved cash enforced", position.position_id))
                        self._sync_stop_order(position, session, order_list, order_slots, stop_order_ids)
                        for intention in position.intentions:
                            if intention.kind is IntentionType.TARGET_LIMIT:
                                target_order_id = f"exit:{intention.intention_id}"
                                if target_order_id not in order_slots:
                                    order_slots[target_order_id] = len(order_list)
                                    order_list.append(SimOrder(target_order_id, symbol, "LIMIT", "SELL",
                                        intention.quantity, intention.price, None, session,
                                        self.policy.order_expiration_sessions, position.proposal_id))
                        slot = order_slots[order_id]
                        updated = order_list[slot]
                        total_filled = already_filled + quantity
                        complete = total_filled >= proposal.quantity_approved
                        order_list[slot] = replace(updated, status="FILLED" if complete else "PARTIALLY_FILLED",
                            filled_quantity=total_filled, reason="filled" if complete else "partial liquidity fill")
                        if complete:
                            pending.pop(symbol, None)
                if last_chance and symbol in pending:
                    self._finalize_partial_entry(symbol, session, active, all_positions,
                        close_by_session, order_list, order_slots, stop_order_ids)
                    self._cancel_pending(symbol, pending, order_list, order_slots, rejected, "entry expired unfilled or partially filled")

            # A new entry can hit its protective stop on the same daily candle. Its newly
            # created targets are held until the next session because intrabar ordering is unknown.
            for symbol in tuple(opened_today):
                position = active.get(symbol)
                bar = bar_by_day.get(symbol)
                if position is None or bar is None or Decimal(str(bar.low)) > position.current_stop:
                    continue
                target_intentions = position.intentions
                stop_fill = min(Decimal(str(bar.open)), position.current_stop) if Decimal(str(bar.open)) <= position.current_stop else position.current_stop
                price = stop_fill * (Decimal("1") - self.policy.slippage_bps / Decimal("10000"))
                position, cash = self._sell(position, symbol, position.remaining_quantity, price, session,
                    f"stop-fill:{position.position_id}:{session}", "same-session protective stop; adverse slippage applied", cash, fills,
                    order_id=stop_order_ids.get(position.position_id))
                position = replace(position, intentions=())
                all_positions = [position if item.position_id == position.position_id else item for item in all_positions]
                self._set_order_status(stop_order_ids.get(position.position_id), order_slots, order_list,
                    "FILLED", position.filled_entry_quantity - sum((f.quantity for f in position.exit_fills[:-1]), Decimal("0")), "same-session protective stop triggered")
                for intention in target_intentions:
                    if intention.kind is IntentionType.TARGET_LIMIT:
                        self._set_order_status(f"exit:{intention.intention_id}", order_slots, order_list,
                            "CANCELLED", Decimal("0"), "same-session protective stop took precedence")
                active.pop(symbol, None)

            equity = cash + sum((position.remaining_quantity * last_marks.get(symbol, Decimal("0"))
                for symbol, position in active.items()), Decimal("0"))
            equity_curve.append((session, equity))
            open_value = sum((p.remaining_quantity * last_marks.get(s, Decimal("0")) for s, p in active.items()), Decimal("0"))
            exposure_curve.append(open_value / equity * 100 if equity > 0 else Decimal("0"))

            portfolio_assessment = self._portfolio_assessment(
                session, equity, previous_equity, previous_high_water,
                previous_drawdown_latch, previous_manual_review, active, pending,
                last_marks, proposal_by_id, portfolio_policy, risk_engine)
            if portfolio_assessment is not None:
                risk_states.append(portfolio_assessment.state)
                previous_high_water = portfolio_assessment.state.high_water_equity
                previous_drawdown_latch = portfolio_assessment.state.drawdown_latched
                previous_manual_review = portfolio_assessment.state.manual_review_required
                risk_events.extend((session, event) for event in portfolio_assessment.events)
                if portfolio_assessment.pending_entries_require_cancel or portfolio_assessment.block_new_entries:
                    for symbol in tuple(pending):
                        self._finalize_partial_entry(symbol, session, active, all_positions,
                            close_by_session, order_list, order_slots, stop_order_ids)
                        self._cancel_pending(symbol, pending, order_list, order_slots, rejected,
                            "portfolio risk latch or incomplete/exceeded risk policy")

            batch = BacktestDecisionBatch()
            if decision_provider is not None:
                if portfolio_assessment is None:
                    raise ValueError("integrated strategy run requires a configured portfolio risk policy")
                reserved_cash = sum((max(Decimal("0"), wrapped.proposal.quantity_approved -
                    (active.get(symbol).filled_entry_quantity if active.get(symbol) else Decimal("0"))) *
                    (wrapped.proposal.entry or Decimal("0")) for symbol, (wrapped, _) in pending.items()), Decimal("0"))
                cap_by_symbol: dict[str, Decimal] = {}
                industries: dict[str, int] = {}
                for symbol, position in active.items():
                    cap_by_symbol[symbol] = position.remaining_quantity * last_marks.get(symbol, Decimal("0"))
                for symbol, (wrapped, _) in pending.items():
                    cap_by_symbol[symbol] = cap_by_symbol.get(symbol, Decimal("0")) + max(Decimal("0"), wrapped.proposal.quantity_approved - (active.get(symbol).filled_entry_quantity if active.get(symbol) else Decimal("0"))) * (wrapped.proposal.entry or Decimal("0"))
                    if wrapped.industry:
                        industries[wrapped.industry] = industries.get(wrapped.industry, 0) + 1
                for symbol, position in active.items():
                    wrapped = proposal_by_id.get(position.proposal_id)
                    if wrapped and wrapped.industry:
                        industries[wrapped.industry] = industries.get(wrapped.industry, 0) + 1
                state = BacktestDecisionState(session, equity, cash, tuple(active.values()),
                    tuple(item[0] for item in pending.values()), portfolio_assessment,
                    cap_by_symbol, industries, reserved_cash)
                batch = decision_provider(state)
                if batch.scan_result is not None:
                    decision_results.append(batch.scan_result)
                for wrapped in batch.proposals:
                    all_proposals.append(wrapped)
                    proposal_by_id[wrapped.proposal_id] = wrapped
                    if not wrapped.proposal.actionable or wrapped.proposal.entry is None or wrapped.proposal.quantity_approved <= 0:
                        continue
                    self._submit(wrapped, session, index, active, pending, order_list, order_slots, rejected, seen_proposals)
                for symbol, evidence in batch.trailing.items():
                    position = active.get(symbol)
                    if position is None:
                        continue
                    price = last_marks.get(symbol)
                    if price is None:
                        continue
                    updated = self.manager.tighten_from_evidence(position, price=price,
                        rs_percentile=evidence.rs_percentile, sma10=evidence.sma10,
                        sma20=evidence.sma20, confirmed_swing_low=evidence.confirmed_swing_low,
                        at=close_by_session[session], reliable=True)
                    active[symbol] = updated
                    all_positions = [updated if item.position_id == updated.position_id else item for item in all_positions]
                    if updated.current_stop != position.current_stop:
                        self._sync_stop_order(updated, session, order_list, order_slots, stop_order_ids)

            for wrapped in static_by_session.get(session, ()):
                if not wrapped.proposal.actionable or wrapped.proposal.entry is None or wrapped.proposal.quantity_approved <= 0:
                    continue
                if portfolio_assessment is not None and portfolio_assessment.block_new_entries:
                    rejected.append(f"{wrapped.proposal.symbol}: blocked by portfolio risk policy")
                    continue
                self._submit(wrapped, session, index, active, pending, order_list, order_slots, rejected, seen_proposals)

            previous_equity = equity

        if "SPY" not in by_symbol or any(session not in by_symbol["SPY"] for session in sessions):
            quality.append("SPY does not have a valid candle on every XNYS session in the run; aligned benchmark return is undefined.")
            benchmark_curve = []
        elif sessions:
            # Split-adjusted SPY close-to-close price return; dividends excluded.
            base = Decimal(str(by_symbol["SPY"][sessions[0]].close))
            benchmark_curve = [(session, self.policy.initial_equity * Decimal(str(by_symbol["SPY"][session].close)) / base)
                for session in sessions]

        trade_history = self._trade_history(all_positions, proposal_by_id, sessions, last_marks)
        metrics = self._metrics(equity_curve, benchmark_curve, trade_history, fills,
            self.policy.initial_equity, start, end, exposure_curve)
        attribution = self._attribution(trade_history)
        regime_configurations = market_regime_configurations or ("exact_index",)
        input_payload = json.dumps({"bars": [_bar_fingerprint(item) for item in sorted(valid_input, key=lambda x:(x.symbol,x.timestamp))],
            "start": str(start), "end": str(end), "policy": asdict(self.policy),
            "market_regime_configurations": regime_configurations,
            "proposals": [asdict(item) for item in all_proposals],
            "scans": [item.scan_id for item in decision_results]}, sort_keys=True, default=str, separators=(",", ":"))
        input_hash = hashlib.sha256(input_payload.encode()).hexdigest()
        material = input_payload + json.dumps({"equity": [(str(d), str(v)) for d,v in equity_curve],
            "fills": [asdict(f) for f in fills]}, sort_keys=True, default=str, separators=(",", ":"))
        run_id = hashlib.sha256(material.encode()).hexdigest()
        return BacktestRun(run_id, start, end, self.policy, tuple(equity_curve), tuple(order_list), tuple(fills),
            tuple(all_positions), tuple(rejected), tuple(ambiguities), metrics, tuple(quality),
            tuple(benchmark_curve), tuple(all_proposals), trade_history, attribution,
            tuple(risk_events), tuple(risk_states), tuple(decision_results), input_hash,
            regime_configurations)

    def _submit(self, wrapped, session, index, active, pending, order_list, order_slots, rejected, seen):
        proposal = wrapped.proposal
        symbol = proposal.symbol.upper()
        if wrapped.proposal_id in seen:
            rejected.append(f"{symbol}: duplicate proposal reservation rejected")
            return
        if symbol in pending or (symbol in active and active[symbol].remaining_quantity > 0):
            rejected.append(f"{symbol}: duplicate or conflicting position reservation rejected")
            return
        if proposal.decision_at.tzinfo is None or proposal.decision_at.utcoffset() is None or proposal.decision_at.astimezone(NEW_YORK).date() != session:
            rejected.append(f"{symbol}: proposal decision timestamp does not belong to submission session")
            return
        order_id = f"entry:{wrapped.proposal_id}"
        order_slots[order_id] = len(order_list)
        order_list.append(SimOrder(order_id, symbol, "LIMIT", "BUY", proposal.quantity_approved,
            proposal.entry, None, session, self.policy.order_expiration_sessions, wrapped.proposal_id))
        pending[symbol] = (wrapped, index)
        seen.add(wrapped.proposal_id)

    @staticmethod
    def _cancel_pending(symbol, pending, orders, slots, rejected, reason):
        wrapped, _ = pending.pop(symbol)
        order_id = f"entry:{wrapped.proposal_id}"
        if order_id in slots:
            slot = slots[order_id]
            order = orders[slot]
            status = "CANCELLED" if order.filled_quantity == 0 else "PARTIALLY_FILLED_CANCELLED"
            orders[slot] = replace(order, status=status, reason=reason)
        rejected.append(f"{symbol}: {reason}")

    def _finalize_partial_entry(self, symbol, session, active, all_positions, close_by_session,
                                orders, slots, stop_order_ids):
        position = active.get(symbol)
        if position is None or position.filled_entry_quantity <= 0 or position.entry_risk_finalized:
            return
        position = self.manager.finalize_entry(position)
        position = replace(position, intentions=self.manager.targets(position, close_by_session[session]))
        active[symbol] = position
        all_positions[:] = [position if item.position_id == position.position_id else item for item in all_positions]
        self._sync_stop_order(position, session, orders, slots, stop_order_ids)
        for intention in position.intentions:
            if intention.kind is IntentionType.TARGET_LIMIT:
                order_id = f"exit:{intention.intention_id}"
                if order_id not in slots:
                    slots[order_id] = len(orders)
                    orders.append(SimOrder(order_id, symbol, "LIMIT", "SELL", intention.quantity,
                        intention.price, None, session, self.policy.order_expiration_sessions,
                        position.proposal_id))

    @staticmethod
    def _set_order_status(order_id, slots, orders, status, filled_quantity, reason):
        if order_id is None or order_id not in slots:
            return
        slot = slots[order_id]
        orders[slot] = replace(orders[slot], status=status,
            filled_quantity=filled_quantity, reason=reason)

    @staticmethod
    def _sync_stop_order(position, session, orders, slots, stop_order_ids):
        current_id = stop_order_ids.get(position.position_id)
        if current_id in slots:
            slot = slots[current_id]
            order = orders[slot]
            if order.stop_price == position.current_stop and order.status == "OPEN":
                orders[slot] = replace(order, quantity=position.remaining_quantity)
                return
            if order.status == "OPEN":
                orders[slot] = replace(order, status="REPLACED", reason="stop tightened; replacement submitted")
        if position.remaining_quantity <= 0:
            return
        new_id = f"stop:{position.position_id}:{len(slots)}"
        slots[new_id] = len(orders)
        orders.append(SimOrder(new_id, position.symbol, "STOP_MARKET", "SELL",
            position.remaining_quantity, None, position.current_stop, session,
            0, position.proposal_id))
        stop_order_ids[position.position_id] = new_id

    def _sell(self, position, symbol, quantity, price, session, event_id, reason, cash, fills, *, order_id=None):
        cost = quantity * self.policy.commission_per_share
        fill = ExecutionEvent(event_id, self.calendar.session_close(session.isoformat()).to_pydatetime(),
            "SELL", quantity, price, cost)
        updated = self.manager.apply_fill(position, fill)
        cash += quantity * price - cost
        fills.append(SimFill(order_id or event_id, symbol, session, "SELL", quantity, price, cost, reason, position.position_id))
        return updated, cash

    def _portfolio_assessment(self, session, equity, session_start, high_water, daily_latched,
                              manual_review, active, pending, marks, proposal_by_id,
                              policy, engine):
        if engine is None or policy is None:
            return None
        planned = sum((max(Decimal("0"), (p.average_entry or p.proposed_entry) - p.original_stop) * p.remaining_quantity for p in active.values()), Decimal("0"))
        capital = sum((p.remaining_quantity * marks.get(symbol, Decimal("0")) for symbol,p in active.items()), Decimal("0"))
        position_capital = {symbol: position.remaining_quantity * marks.get(symbol, Decimal("0"))
            for symbol, position in active.items()}
        industries: dict[str, int] = {}
        for symbol, (wrapped, _) in pending.items():
            remaining = max(Decimal("0"), wrapped.proposal.quantity_approved - (active[symbol].filled_entry_quantity if symbol in active else Decimal("0")))
            planned += wrapped.proposal.planned_risk * remaining / wrapped.proposal.quantity_approved if wrapped.proposal.quantity_approved else Decimal("0")
            capital += remaining * (wrapped.proposal.entry or Decimal("0"))
            position_capital[symbol] = position_capital.get(symbol, Decimal("0")) + remaining * (wrapped.proposal.entry or Decimal("0"))
            if wrapped.industry:
                industries[wrapped.industry] = industries.get(wrapped.industry, 0) + 1
        for position in active.values():
            wrapped = proposal_by_id.get(position.proposal_id)
            if wrapped and wrapped.industry:
                industries[wrapped.industry] = industries.get(wrapped.industry, 0) + 1
        # PortfolioRiskEngine's P&L inputs reconcile to mark-to-market equity change, including fees.
        daily_change = equity - session_start
        state = PortfolioRiskState(session, session_start, max(high_water, session_start), False,
            daily_latched, manual_review)
        return engine.assess(state, as_of=session, equity=equity, realized_pnl=daily_change,
            unrealized_pnl=Decimal("0"), external_flows=Decimal("0"),
            open_positions=len(active), pending_entries=len(pending), industry_counts=industries,
            planned_downside=planned, capital_exposure=capital, inputs_valid=True,
            position_capital=position_capital)

    @staticmethod
    def _trade_history(positions, metadata, sessions, marks):
        positions_by_id = {item.position_id: item for item in positions}
        records = []
        session_index = {day: index for index, day in enumerate(sessions)}
        for position in positions_by_id.values():
            if not position.entry_fills or position.average_entry is None:
                continue
            wrapped = metadata.get(position.proposal_id)
            exits = position.exit_fills
            exit_quantity = sum((event.quantity for event in exits), Decimal("0"))
            average_exit = (sum((event.quantity * event.price for event in exits), Decimal("0")) / exit_quantity
                            if exit_quantity else None)
            entry_day = position.entry_fills[0].at.astimezone(UTC).date()
            exit_day = exits[-1].at.astimezone(UTC).date() if exits else None
            holding = session_index[exit_day] - session_index[entry_day] + 1 if exit_day in session_index and entry_day in session_index else None
            risk = position.actual_initial_risk
            mark = marks.get(position.symbol.upper()) if position.remaining_quantity > 0 else average_exit
            unrealized = ((mark - position.average_entry) * position.remaining_quantity
                          if mark is not None and position.average_entry is not None else Decimal("0"))
            records.append(BacktestTrade(position.position_id, position.proposal_id, position.symbol,
                wrapped.proposal.strategy.value if wrapped else "UNKNOWN", wrapped.regime if wrapped else None,
                wrapped.vcp_confidence if wrapped else None, entry_day, exit_day, position.filled_entry_quantity,
                position.average_entry, average_exit, position.realized_net_pnl,
                position.remaining_quantity, mark, unrealized, position.realized_net_pnl + unrealized, risk,
                position.realized_net_pnl / risk if risk and position.status is PositionStatus.CLOSED else None,
                holding if position.status is PositionStatus.CLOSED else None, position.costs,
                wrapped.rs_percentile if wrapped else None))
        return tuple(records)

    @staticmethod
    def _attribution(trades):
        result = []
        for dimension, key_fn in (("strategy", lambda x: x.strategy), ("regime", lambda x: x.regime or "UNKNOWN"),
                                  ("vcp_confidence", lambda x: "UNKNOWN" if x.vcp_confidence is None else "HIGH" if x.vcp_confidence >= 75 else "MEDIUM" if x.vcp_confidence >= 50 else "LOW")):
            categories = sorted({key_fn(item) for item in trades if item.exit_session is not None})
            for category in categories:
                group = [item for item in trades if item.exit_session is not None and key_fn(item) == category]
                rs = [item.realized_r for item in group if item.realized_r is not None]
                result.append(BacktestAttribution(dimension, category, len(group),
                    sum(item.realized_net_pnl > 0 for item in group),
                    sum((item.realized_net_pnl for item in group), Decimal("0")),
                    sum(rs, Decimal("0")) / len(rs) if rs else None))
        return tuple(result)

    @staticmethod
    def _metrics(curve, benchmark_curve, trades, fills, starting, start, end, exposure_curve):
        ending = curve[-1][1] if curve else starting
        total = (ending / starting - 1) * 100
        drawdown = _max_drawdown(curve, starting)
        closed = [item for item in trades if item.exit_session is not None]
        winners = [item.realized_net_pnl for item in closed if item.realized_net_pnl > 0]
        losers = [item.realized_net_pnl for item in closed if item.realized_net_pnl < 0]
        win_net, loss_net = sum(winners, Decimal("0")), -sum(losers, Decimal("0"))
        duration_days = (end - start).days
        annual = ((ending / starting) ** (Decimal(365) / Decimal(duration_days)) - 1) * 100 if ending > 0 and duration_days >= 365 else None
        bench_return = (benchmark_curve[-1][1] / starting - 1) * 100 if benchmark_curve else None
        bench_dd = _max_drawdown(benchmark_curve, starting) if benchmark_curve else None
        holdings = [item.holding_sessions for item in closed if item.holding_sessions is not None]
        r_values = [item.realized_r for item in closed if item.realized_r is not None]
        max_exposure = max(exposure_curve, default=Decimal("0"))
        avg_exposure = sum(exposure_curve, Decimal("0")) / len(exposure_curve) if exposure_curve else None
        frequency = Decimal(len(closed)) * Decimal("365") / Decimal(duration_days) if duration_days >= 365 else None
        return BacktestMetrics(starting, ending, total, annual, drawdown, len(closed),
            Decimal(len(winners)) / len(closed) * 100 if closed else None,
            sum(winners, Decimal("0")) / len(winners) if winners else None,
            sum(losers, Decimal("0")) / len(losers) if losers else None,
            win_net / loss_net if loss_net else None,
            sum((item.realized_net_pnl for item in closed), Decimal("0")) / len(closed) if closed else None,
            sum((item.costs for item in fills), Decimal("0")),
            sum(item.exit_session is None for item in trades), bench_return, bench_dd,
            total - bench_return if bench_return is not None else None,
            Decimal(sum(holdings)) / len(holdings) if holdings else None,
            sum(r_values, Decimal("0")) / len(r_values) if r_values else None,
            avg_exposure, max_exposure, frequency)


def _max_drawdown(curve, starting: Decimal) -> Decimal:
    peak = starting
    result = Decimal("0")
    for _, value in curve:
        peak = max(peak, value)
        if peak > 0:
            result = max(result, (peak - value) / peak * 100)
    return result


def _indicator_decimal(value) -> Decimal | None:
    return Decimal(str(value)) if value is not None and Decimal(str(value)).is_finite() else None


def _bar_fingerprint(bar: DailyBar) -> dict[str, str | None]:
    return {"symbol": bar.symbol.upper(), "timestamp": bar.timestamp.astimezone(UTC).isoformat(),
        "open": str(bar.open), "high": str(bar.high), "low": str(bar.low),
        "close": str(bar.close), "volume": str(bar.volume)}


class SQLiteBacktestRepository:
    def __init__(self, path: str):
        self.path = path
        with sqlite3.connect(path) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("CREATE TABLE IF NOT EXISTS backtest_runs (run_id TEXT PRIMARY KEY, input_hash TEXT NOT NULL, payload TEXT NOT NULL)")
            for name in ("orders", "fills", "equity", "trades", "risk_events", "attribution", "scans"):
                db.execute(f"CREATE TABLE IF NOT EXISTS backtest_{name} (run_id TEXT NOT NULL REFERENCES backtest_runs(run_id), ordinal INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(run_id, ordinal))")
    def persist(self, run: BacktestRun) -> None:
        payload = _stable_json(asdict(run))
        rows = {
            "orders": run.orders, "fills": run.fills, "equity": run.equity_curve,
            "trades": run.trades, "risk_events": run.risk_events,
            "attribution": run.attribution, "scans": run.scans,
        }
        with sqlite3.connect(self.path) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT OR IGNORE INTO backtest_runs VALUES (?, ?, ?)", (run.run_id, run.input_hash, payload))
                stored = db.execute("SELECT input_hash, payload FROM backtest_runs WHERE run_id=?", (run.run_id,)).fetchone()
                if stored != (run.input_hash, payload):
                    raise ValueError("backtest run ID conflicts with immutable stored inputs or outputs")
                for name, values in rows.items():
                    for ordinal, value in enumerate(values):
                        item = _stable_json(value)
                        db.execute(f"INSERT OR IGNORE INTO backtest_{name} VALUES (?, ?, ?)", (run.run_id, ordinal, item))
                        existing = db.execute(f"SELECT payload FROM backtest_{name} WHERE run_id=? AND ordinal=?", (run.run_id, ordinal)).fetchone()
                        if existing is None or existing[0] != item:
                            raise ValueError(f"immutable backtest {name} record conflicts with stored run")
                db.commit()
            except Exception:
                db.rollback()
                raise
    def get(self, run_id: str) -> dict | None:
        with sqlite3.connect(self.path) as db: row = db.execute("SELECT payload FROM backtest_runs WHERE run_id=?", (run_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def records(self, run_id: str, kind: str) -> tuple[dict, ...]:
        if kind not in {"orders", "fills", "equity", "trades", "risk_events", "attribution", "scans"}:
            raise ValueError("unknown backtest record kind")
        with sqlite3.connect(self.path) as db:
            rows = db.execute(f"SELECT payload FROM backtest_{kind} WHERE run_id=? ORDER BY ordinal", (run_id,)).fetchall()
        return tuple(json.loads(row[0]) for row in rows)


def _stable_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True)
