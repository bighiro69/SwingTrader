"""Chronological, broker-independent position and exit decision management."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal, ROUND_DOWN
from enum import StrEnum
from typing import Sequence
import hashlib
import json
from dataclasses import asdict

from swing_trader.storage.sqlite import SQLiteDatabase

from swing_trader.data.historical_bars import DailyBar
from swing_trader.risk.portfolio import EarningsCalendar, EarningsRecord
from swing_trader.risk.trade_construction import Proposal


class PositionStatus(StrEnum):
    PENDING_ENTRY = "PENDING_ENTRY"
    OPEN = "OPEN"
    PARTIALLY_EXITED = "PARTIALLY_EXITED"
    CLOSED = "CLOSED"
    CANCELLED = "CANCELLED"


class IntentionType(StrEnum):
    TARGET_LIMIT = "TARGET_LIMIT"
    PROTECTIVE_STOP_MARKET = "PROTECTIVE_STOP_MARKET"
    TRAILING_STOP_MARKET = "TRAILING_STOP_MARKET"
    EXIT_RECOMMENDATION = "EXIT_RECOMMENDATION"


@dataclass(frozen=True)
class ExecutionEvent:
    event_id: str
    at: datetime
    side: str
    quantity: Decimal
    price: Decimal
    costs: Decimal = Decimal("0")


@dataclass(frozen=True)
class ExitIntention:
    intention_id: str
    kind: IntentionType
    quantity: Decimal
    price: Decimal
    reason: str
    created_at: datetime


@dataclass(frozen=True)
class Position:
    position_id: str
    proposal_id: str
    symbol: str
    status: PositionStatus
    proposed_entry: Decimal
    original_stop: Decimal
    current_stop: Decimal
    original_quantity: Decimal
    entry_fills: tuple[ExecutionEvent, ...] = ()
    exit_fills: tuple[ExecutionEvent, ...] = ()
    intentions: tuple[ExitIntention, ...] = ()
    realized_gross_pnl: Decimal = Decimal("0")
    costs: Decimal = Decimal("0")
    policy_version: str = "position-v1"
    entry_risk_finalized: bool = False

    @property
    def filled_entry_quantity(self) -> Decimal:
        return sum((f.quantity for f in self.entry_fills), Decimal("0"))

    @property
    def remaining_quantity(self) -> Decimal:
        return self.filled_entry_quantity - sum((f.quantity for f in self.exit_fills), Decimal("0"))

    @property
    def average_entry(self) -> Decimal | None:
        q = self.filled_entry_quantity
        return sum((f.quantity * f.price for f in self.entry_fills), Decimal("0")) / q if q else None

    @property
    def planned_initial_risk(self) -> Decimal:
        return max(Decimal("0"), self.proposed_entry - self.original_stop) * self.original_quantity

    @property
    def actual_initial_risk(self) -> Decimal | None:
        avg = self.average_entry
        return max(Decimal("0"), avg - self.original_stop) * self.filled_entry_quantity if avg is not None and self.entry_risk_finalized else None

    @property
    def realized_net_pnl(self) -> Decimal:
        return self.realized_gross_pnl - self.costs


class PositionManager:
    def __init__(self, *, target_2r_fraction: Decimal = Decimal("0.333333"),
                 target_3r_fraction: Decimal = Decimal("0.333333"),
                 strong_momentum_rs: Decimal = Decimal("80"),
                 normal_momentum_rs: Decimal = Decimal("60"),
                 deterioration_required: int = 2):
        self.target_2r_fraction = target_2r_fraction
        self.target_3r_fraction = target_3r_fraction
        self.strong_momentum_rs, self.normal_momentum_rs = strong_momentum_rs, normal_momentum_rs
        self.deterioration_required = deterioration_required

    def from_proposal(self, proposal_id: str, proposal: Proposal) -> Position:
        if not proposal.actionable or proposal.entry is None or proposal.stop is None:
            raise ValueError("only actionable proposals can create pending positions")
        return Position(proposal_id, proposal_id, proposal.symbol, PositionStatus.PENDING_ENTRY,
                        proposal.entry, proposal.stop, proposal.stop, proposal.quantity_approved)

    def apply_fill(self, position: Position, event: ExecutionEvent, *, finalize_entry: bool = False) -> Position:
        if event.at.tzinfo is None or event.at.utcoffset() is None or event.quantity <= 0 or event.price <= 0 or event.costs < 0:
            raise ValueError("fill requires aware time and positive quantity/price and nonnegative costs")
        if event.side not in {"BUY", "SELL"}:
            raise ValueError("fill side must be BUY or SELL")
        if event.side == "BUY":
            if position.status not in {PositionStatus.PENDING_ENTRY, PositionStatus.OPEN} or position.filled_entry_quantity + event.quantity > position.original_quantity:
                raise ValueError("entry fill exceeds remaining planned entry quantity")
            fills = position.entry_fills + (event,)
            finalized = finalize_entry or sum((x.quantity for x in fills), Decimal("0")) == position.original_quantity
            status = PositionStatus.OPEN
            return replace(position, status=status, entry_fills=fills, costs=position.costs + event.costs, entry_risk_finalized=finalized)
        if event.quantity > position.remaining_quantity:
            raise ValueError("exit fill exceeds remaining position quantity")
        avg = position.average_entry
        gross = (event.price - avg) * event.quantity if avg is not None else Decimal("0")
        exits = position.exit_fills + (event,)
        status = PositionStatus.CLOSED if position.remaining_quantity == event.quantity else PositionStatus.PARTIALLY_EXITED
        return replace(position, status=status, exit_fills=exits, realized_gross_pnl=position.realized_gross_pnl + gross,
                       costs=position.costs + event.costs)

    def finalize_entry(self, position: Position) -> Position:
        """Finalize the R basis when an entry order ends below its planned quantity."""
        if position.filled_entry_quantity <= 0 or position.entry_risk_finalized:
            return position
        if position.status not in {PositionStatus.OPEN, PositionStatus.PARTIALLY_EXITED}:
            return position
        return replace(position, entry_risk_finalized=True)

    def targets(self, position: Position, at: datetime, *, pending_reserved: Decimal = Decimal("0")) -> tuple[ExitIntention, ...]:
        risk = position.actual_initial_risk
        avg = position.average_entry
        if risk is None or avg is None or risk <= 0: return ()
        per_share = risk / position.filled_entry_quantity
        made = []
        for multiple, fraction in ((Decimal("2"), self.target_2r_fraction), (Decimal("3"), self.target_3r_fraction)):
            qty = min(position.remaining_quantity - sum((x.quantity for x in made), Decimal("0")),
                      (position.original_quantity * fraction).to_integral_value(rounding=ROUND_DOWN))
            price = avg + multiple * per_share
            already = any(i.kind is IntentionType.TARGET_LIMIT and i.price == price for i in position.intentions)
            if qty > 0 and not already and position.remaining_quantity - pending_reserved > 0:
                made.append(ExitIntention(f"{position.position_id}:target:{multiple}", IntentionType.TARGET_LIMIT,
                                          min(qty, position.remaining_quantity - pending_reserved), price,
                                          f"{multiple}R planned target; fill is not assumed", at))
        return tuple(made)

    def trailing_reference(self, *, rs_percentile: Decimal | None, sma10: Decimal | None,
                           sma20: Decimal | None, confirmed_swing_low: Decimal | None) -> tuple[Decimal | None, str]:
        """Choose the documented trailing reference; caller supplies completed-bar evidence."""
        if rs_percentile is None:
            return None, "Momentum evidence is unavailable."
        if rs_percentile >= self.strong_momentum_rs:
            return sma10, "Strong momentum: completed-bar SMA10 reference."
        reference = confirmed_swing_low if confirmed_swing_low is not None else sma20
        return reference, ("Normal momentum: confirmed swing-low reference." if confirmed_swing_low is not None
                           else "Normal momentum: completed-bar SMA20 reference.")

    def tighten_from_evidence(self, position: Position, *, price: Decimal,
                              rs_percentile: Decimal | None, sma10: Decimal | None,
                              sma20: Decimal | None, confirmed_swing_low: Decimal | None,
                              at: datetime, reliable: bool) -> Position:
        reference, explanation = self.trailing_reference(rs_percentile=rs_percentile, sma10=sma10,
            sma20=sma20, confirmed_swing_low=confirmed_swing_low)
        updated, intention = self.tighten_stop(position, reference, price, at,
            reliable=reliable, explanation=explanation)
        if intention is None:
            return updated
        # Replace the active trailing reservation and keep the original protective stop as history/state.
        active = tuple(x for x in updated.intentions if x.kind is not IntentionType.TRAILING_STOP_MARKET)
        return replace(updated, intentions=active + (intention,))

    def monitor_stop(self, position: Position, bar: DailyBar, *, reliable: bool) -> tuple[ExitIntention, ...]:
        if not reliable or bar.timestamp.tzinfo is None or position.remaining_quantity <= 0:
            return ()
        if Decimal(str(bar.low)) <= position.current_stop:
            return (ExitIntention(f"{position.position_id}:stop:{bar.timestamp.isoformat()}",
                IntentionType.PROTECTIVE_STOP_MARKET, position.remaining_quantity, position.current_stop,
                "Completed candle low reached protective stop; actual fill may gap below stop.", bar.timestamp),)
        return ()

    def tighten_stop(self, position: Position, reference: Decimal | None, price: Decimal,
                     at: datetime, *, reliable: bool, explanation: str) -> tuple[Position, ExitIntention | None]:
        if not reliable or reference is None or reference <= position.current_stop or reference >= price:
            return position, None
        updated = replace(position, current_stop=reference)
        return updated, ExitIntention(f"{position.position_id}:trail:{at.isoformat()}",
            IntentionType.TRAILING_STOP_MARKET, position.remaining_quantity, reference, explanation, at)

    def momentum(self, *, rs_percentile: Decimal | None, heavy_volume_sell: bool | None,
                 below_important_ma: bool | None, failed_breakout: bool | None,
                 support_deteriorated: bool | None) -> tuple[str, tuple[str, ...]]:
        measures = {"declining_rs": rs_percentile is not None and rs_percentile < self.normal_momentum_rs,
                    "heavy_volume_selling": heavy_volume_sell, "lost_moving_average": below_important_ma,
                    "failed_breakout": failed_breakout, "support_deterioration": support_deteriorated}
        known = [v for v in measures.values() if v is not None]
        if len(known) < self.deterioration_required: return "INDETERMINATE", tuple(k for k,v in measures.items() if v)
        evidence = tuple(k for k,v in measures.items() if v is True)
        if len(evidence) >= self.deterioration_required: return "EXIT_RECOMMENDATION", evidence
        if evidence: return "WARNING", evidence
        return "HEALTHY", ()

    @staticmethod
    def unrealized(position: Position, current_price: Decimal, costs_remaining: Decimal = Decimal("0")) -> Decimal:
        return ((current_price - position.average_entry) * position.remaining_quantity - costs_remaining
                if position.average_entry is not None else Decimal("0"))

    @staticmethod
    def combined_r(position: Position, current_price: Decimal) -> Decimal | None:
        risk = position.actual_initial_risk
        if not risk: return None
        return (position.realized_net_pnl + PositionManager.unrealized(position, current_price)) / risk


class PositionMonitoring:
    def __init__(self, earnings: EarningsCalendar | None = None): self.earnings = earnings or EarningsCalendar()

    def events(self, position: Position, today: date, earnings: tuple[EarningsRecord, ...],
               trading_sessions_held: int, calendar_days_held: int) -> tuple[str, ...]:
        events = []
        decision = self.earnings.evaluate(position.symbol, today, earnings)
        if decision.sessions_until == 5: events.append("EARNINGS_WARNING_5_SESSIONS")
        if decision.sessions_until == 1: events.append("EARNINGS_WARNING_1_SESSION")
        if trading_sessions_held >= 20: events.append("HOLDING_PERIOD_REVIEW_4_WEEKS")
        elif trading_sessions_held >= 5: events.append("HOLDING_PERIOD_REVIEW_1_WEEK")
        return tuple(events)


class SQLitePositionRepository:
    """Append-only event journal with verified latest position snapshots."""
    def __init__(self, database: SQLiteDatabase):
        self.db = database
        database.initialize()
        with database.transaction() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS position_events (event_id TEXT PRIMARY KEY, position_id TEXT NOT NULL, event_type TEXT NOT NULL, occurred_at TEXT NOT NULL, payload TEXT NOT NULL)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_position_events_position_time ON position_events(position_id, occurred_at)")
            conn.execute("CREATE TABLE IF NOT EXISTS position_snapshots (position_id TEXT PRIMARY KEY, event_id TEXT NOT NULL, payload TEXT NOT NULL)")

    @staticmethod
    def _json(value) -> str:
        def convert(obj):
            if isinstance(obj, (Decimal, datetime, date, StrEnum)): return str(obj.value if isinstance(obj, StrEnum) else obj)
            if hasattr(obj, "__dataclass_fields__"): return asdict(obj)
            raise TypeError(type(obj).__name__)
        return json.dumps(value, sort_keys=True, separators=(",", ":"), default=convert)

    def append(self, position: Position, event_id: str, event_type: str, occurred_at: datetime, payload: dict) -> None:
        raw = self._json(payload)
        key = hashlib.sha256(f"{event_id}:{position.position_id}:{event_type}:{occurred_at.isoformat()}:{raw}".encode()).hexdigest()
        snapshot = self._json(position)
        with self.db.transaction() as conn:
            conn.execute("INSERT OR IGNORE INTO position_events VALUES (?, ?, ?, ?, ?)", (key, position.position_id, event_type, occurred_at.isoformat(), raw))
            conn.execute("INSERT INTO position_snapshots VALUES (?, ?, ?) ON CONFLICT(position_id) DO UPDATE SET event_id=excluded.event_id, payload=excluded.payload", (position.position_id, key, snapshot))

    def load(self, position_id: str) -> Position | None:
        with self.db.connection() as conn: row = conn.execute("SELECT event_id, payload FROM position_snapshots WHERE position_id=?", (position_id,)).fetchone()
        if row is None: return None
        with self.db.connection() as conn: exists = conn.execute("SELECT 1 FROM position_events WHERE event_id=? AND position_id=?", (row["event_id"], position_id)).fetchone()
        if not exists: raise ValueError("position snapshot does not reference a stored event")
        data = json.loads(row["payload"])
        def fill(item): return ExecutionEvent(item["event_id"], datetime.fromisoformat(item["at"]), item["side"], Decimal(item["quantity"]), Decimal(item["price"]), Decimal(item["costs"]))
        def intention(item): return ExitIntention(item["intention_id"], IntentionType(item["kind"]), Decimal(item["quantity"]), Decimal(item["price"]), item["reason"], datetime.fromisoformat(item["created_at"]))
        return Position(data["position_id"], data["proposal_id"], data["symbol"], PositionStatus(data["status"]), Decimal(data["proposed_entry"]), Decimal(data["original_stop"]), Decimal(data["current_stop"]), Decimal(data["original_quantity"]), tuple(fill(x) for x in data["entry_fills"]), tuple(fill(x) for x in data["exit_fills"]), tuple(intention(x) for x in data["intentions"]), Decimal(data["realized_gross_pnl"]), Decimal(data["costs"]), data["policy_version"], data["entry_risk_finalized"])
