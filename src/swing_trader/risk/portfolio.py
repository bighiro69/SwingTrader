from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
import json
import sqlite3

import exchange_calendars as xcals


@dataclass(frozen=True)
class EarningsRecord:
    symbol: str
    session_date: date
    timing: str  # BMO, AMC, UNKNOWN
    source: str
    source_id: str
    reliable: bool
    revision: int = 0


@dataclass(frozen=True)
class EarningsDecision:
    clear: bool
    sessions_until: int | None
    warning: str | None
    reason: str


class EarningsCalendar:
    """Provider-neutral evaluator; caller supplies only verified future schedules."""
    def __init__(self, calendar=None) -> None:
        self.calendar = calendar or xcals.get_calendar("XNYS")

    def evaluate(self, symbol: str, as_of: date, records: tuple[EarningsRecord, ...]) -> EarningsDecision:
        matches = [r for r in records if r.symbol.upper() == symbol.upper() and r.session_date >= as_of]
        if not matches or any(not r.reliable or not r.source.strip() or not r.source_id.strip() for r in matches):
            return EarningsDecision(False, None, None, "Reliable future earnings schedule is unavailable.")
        nearest = min(matches, key=lambda r: (r.session_date, -r.revision))
        if nearest.timing not in {"BMO", "AMC", "UNKNOWN"}:
            return EarningsDecision(False, None, None, "Earnings timing is invalid.")
        sessions = self.calendar.sessions_in_range(as_of.isoformat(), nearest.session_date.isoformat())
        count = max(0, len(sessions) - 1)
        if nearest.session_date == as_of and nearest.timing == "AMC":
            count = 0
        warning = "earnings within 1 session" if count <= 1 else "earnings within 5 sessions" if count <= 5 else None
        return EarningsDecision(count > 5, count, warning,
            "Entry blocked within five XNYS sessions of earnings." if count <= 5 else "Outside five-session earnings restriction.")


@dataclass(frozen=True)
class PortfolioRiskState:
    session_date: date
    session_start_equity: Decimal
    high_water_equity: Decimal
    daily_latched: bool = False
    drawdown_latched: bool = False
    manual_review_required: bool = False


@dataclass(frozen=True)
class PortfolioRiskAssessment:
    state: PortfolioRiskState
    block_new_entries: bool
    pending_entries_require_cancel: bool
    preserve_existing_protection: bool
    events: tuple[str, ...]
    exposure_valid: bool
    aggregate_risk: Decimal
    aggregate_capital: Decimal
    risk_capacity: Decimal | None = None
    capital_capacity: Decimal | None = None


@dataclass(frozen=True)
class PortfolioPolicy:
    max_positions: int = 8
    max_per_industry: int = 2
    max_aggregate_risk_pct: Decimal | None = None
    max_capital_exposure_pct: Decimal | None = None
    max_single_position_capital_pct: Decimal | None = None
    daily_loss_limit_pct: Decimal = Decimal("2.5")
    max_drawdown_pct: Decimal = Decimal("10")


class SQLitePortfolioRiskState:
    """Single-row persistent latch; updates are transactional and restart-safe."""
    def __init__(self, path: str | Path):
        self.path = str(path)
        with self._connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS portfolio_risk_state (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)")

    def _connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    def load(self) -> PortfolioRiskState | None:
        with self._connect() as db:
            row = db.execute("SELECT payload FROM portfolio_risk_state WHERE id=1").fetchone()
        if row is None: return None
        value = json.loads(row["payload"])
        return PortfolioRiskState(date.fromisoformat(value["session_date"]), Decimal(value["session_start_equity"]), Decimal(value["high_water_equity"]), value["daily_latched"], value["drawdown_latched"], value["manual_review_required"])

    def save(self, state: PortfolioRiskState) -> None:
        payload = json.dumps({"session_date": state.session_date.isoformat(), "session_start_equity": str(state.session_start_equity), "high_water_equity": str(state.high_water_equity), "daily_latched": state.daily_latched, "drawdown_latched": state.drawdown_latched, "manual_review_required": state.manual_review_required}, sort_keys=True)
        with self._connect() as db:
            db.execute("INSERT INTO portfolio_risk_state VALUES(1, ?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload", (payload,))


class PortfolioRiskEngine:
    def __init__(self, policy: PortfolioPolicy = PortfolioPolicy(), store: SQLitePortfolioRiskState | None = None):
        self.policy, self.store = policy, store

    def assess(self, state: PortfolioRiskState, *, as_of: date, equity: Decimal,
               realized_pnl: Decimal, unrealized_pnl: Decimal, external_flows: Decimal,
               open_positions: int, pending_entries: int, industry_counts: dict[str, int],
               planned_downside: Decimal, capital_exposure: Decimal, inputs_valid: bool,
               position_capital: dict[str, Decimal] | None = None) -> PortfolioRiskAssessment:
        events = []
        daily_latch, dd_latch = state.daily_latched, state.drawdown_latched
        start_equity = state.session_start_equity
        high_water = max(state.high_water_equity, equity)
        if as_of > state.session_date:
            start_equity, daily_latch = equity, False
        # P&L is passed net of trading costs; external flows are removed from performance.
        performance = realized_pnl + unrealized_pnl - external_flows
        if start_equity > 0 and performance / start_equity * 100 <= -self.policy.daily_loss_limit_pct:
            daily_latch = True
        if high_water > 0 and (high_water - equity) / high_water * 100 >= self.policy.max_drawdown_pct:
            dd_latch = True
        if daily_latch: events.append("DAILY_LOSS_LIMIT_REACHED")
        if dd_latch: events.append("MAX_DRAWDOWN_REACHED_MANUAL_REVIEW_REQUIRED")
        if open_positions + pending_entries > self.policy.max_positions: events.append("POSITION_LIMIT_EXCEEDED")
        if any(count > self.policy.max_per_industry for count in industry_counts.values()): events.append("INDUSTRY_LIMIT_EXCEEDED")
        exposure_valid = (inputs_valid and equity > 0 and
            self.policy.max_aggregate_risk_pct is not None and
            self.policy.max_capital_exposure_pct is not None and
            self.policy.max_single_position_capital_pct is not None)
        if not exposure_valid: events.append("PORTFOLIO_POLICY_OR_DATA_INCOMPLETE")
        if exposure_valid and equity > 0:
            if planned_downside / equity * 100 > self.policy.max_aggregate_risk_pct: events.append("AGGREGATE_RISK_LIMIT_EXCEEDED")
            if capital_exposure / equity * 100 > self.policy.max_capital_exposure_pct: events.append("CAPITAL_EXPOSURE_LIMIT_EXCEEDED")
            if any(value / equity * 100 > self.policy.max_single_position_capital_pct
                   for value in (position_capital or {}).values()):
                events.append("SINGLE_POSITION_CAPITAL_LIMIT_EXCEEDED")
        next_state = PortfolioRiskState(as_of, start_equity, high_water, daily_latch, dd_latch, state.manual_review_required or dd_latch)
        if self.store: self.store.save(next_state)
        block = bool(events) or next_state.manual_review_required
        risk_capacity = (max(Decimal("0"), equity * self.policy.max_aggregate_risk_pct / Decimal("100") - planned_downside)
                         if exposure_valid else None)
        capital_capacity = (max(Decimal("0"), equity * self.policy.max_capital_exposure_pct / Decimal("100") - capital_exposure)
                            if exposure_valid else None)
        return PortfolioRiskAssessment(next_state, block, daily_latch or dd_latch, True, tuple(events), exposure_valid,
            planned_downside, capital_exposure, risk_capacity, capital_capacity)
