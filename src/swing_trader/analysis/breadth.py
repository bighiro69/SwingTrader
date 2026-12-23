from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
from typing import Sequence

from swing_trader.analysis.market_regime import BreadthObservation
from swing_trader.data.historical_bars import DailyBar

UTC = timezone.utc


@dataclass(frozen=True)
class UniverseMembershipSnapshot:
    session_date: date
    symbols: tuple[str, ...]
    source: str
    source_id: str
    available_at: datetime
    complete: bool

    def __post_init__(self):
        if self.available_at.tzinfo is None or self.available_at.utcoffset() is None:
            raise ValueError("membership available_at must be timezone-aware")
        if not self.source.strip() or not self.source_id.strip():
            raise ValueError("membership source provenance is required")
        if not self.symbols or len(set(item.upper() for item in self.symbols)) != len(self.symbols):
            raise ValueError("membership must be non-empty and contain unique symbols")


@dataclass(frozen=True)
class BreadthCalculation:
    observation: BreadthObservation | None
    session_date: date
    membership_count: int
    covered_count: int
    above_sma50_count: int
    missing_symbols: tuple[str, ...]
    complete: bool
    reason: str


def calculate_market_breadth(membership: UniverseMembershipSnapshot,
                             candles: Sequence[DailyBar], *,
                             session_close: datetime) -> BreadthCalculation:
    """Percent of the exact supplied eligible members closing above their 50-session SMA.

    Every member must have 50 valid session bars ending on this date; otherwise the
    result is indeterminate. No watchlist expansion, proxy or missing-name omission.
    """
    if session_close.tzinfo is None or session_close.utcoffset() is None:
        raise ValueError("session_close must be timezone-aware")
    if session_close.astimezone(UTC).date() != membership.session_date:
        return BreadthCalculation(None, membership.session_date, len(membership.symbols), 0,
            0, tuple(sorted(membership.symbols)), False, "session close does not match the membership snapshot date")
    if membership.available_at.astimezone(UTC) > session_close.astimezone(UTC):
        return BreadthCalculation(None, membership.session_date, len(membership.symbols), 0,
            0, tuple(sorted(membership.symbols)), False, "universe membership was not available by the decision close")
    if not membership.complete:
        return BreadthCalculation(None, membership.session_date, len(membership.symbols), 0,
            0, tuple(sorted(membership.symbols)), False, "eligible universe membership snapshot is incomplete")
    by_symbol: dict[str, dict[date, DailyBar]] = {}
    for bar in candles:
        if bar.timestamp.tzinfo is None or bar.timestamp.utcoffset() is None:
            continue
        day = bar.timestamp.astimezone(UTC).date()
        if day > membership.session_date:
            continue
        by_symbol.setdefault(bar.symbol.upper(), {})[day] = bar
    above, covered, missing = 0, 0, []
    for symbol in membership.symbols:
        rows = by_symbol.get(symbol.upper(), {})
        history = sorted((day, row) for day, row in rows.items() if day <= membership.session_date)
        if not history or history[-1][0] != membership.session_date or len(history) < 50:
            missing.append(symbol.upper())
            continue
        last_50 = history[-50:]
        if len({day for day, _ in last_50}) != 50:
            missing.append(symbol.upper())
            continue
        close = Decimal(str(last_50[-1][1].close))
        sma = sum((Decimal(str(row.close)) for _, row in last_50), Decimal("0")) / Decimal("50")
        covered += 1
        above += int(close > sma)
    if missing or covered != len(membership.symbols):
        return BreadthCalculation(None, membership.session_date, len(membership.symbols),
            covered, above, tuple(sorted(missing)), False,
            "breadth unavailable because at least one eligible member lacks a complete 50-session candle history")
    percent = Decimal(above) / Decimal(covered) * 100
    source_id = hashlib.sha256(json.dumps({"membership": membership.source_id,
        "date": membership.session_date.isoformat(), "members": sorted(item.upper() for item in membership.symbols),
        "above": above, "covered": covered}, sort_keys=True).encode()).hexdigest()
    observation = BreadthObservation(percent, session_close, "swingtrader_verified_universe_breadth", source_id,
        available_at=session_close, availability_verified=True)
    return BreadthCalculation(observation, membership.session_date, len(membership.symbols),
        covered, above, (), True, "computed from every member in the complete eligible universe snapshot")
