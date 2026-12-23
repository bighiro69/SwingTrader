from datetime import date, datetime, timezone
from dataclasses import replace
from decimal import Decimal

from swing_trader.backtest import BacktestPolicy, HistoricalBacktester
from swing_trader.data.historical_bars import DailyBar
from swing_trader.risk import PortfolioPolicy, SignalStatus, SQLitePortfolioRiskState
from swing_trader.risk.trade_construction import EntryStrategy, Proposal

UTC = timezone.utc


def proposal():
    return Proposal("XYZ", EntryStrategy.BREAKOUT, SignalStatus.CONFIRMED, True,
        Decimal("100"), Decimal("95"), Decimal("5"), Decimal("5"), Decimal("25"),
        Decimal("25"), Decimal("110"), Decimal("115"), Decimal("1"), Decimal("1"),
        Decimal("3"), (), (), datetime(2025, 1, 6, 22, tzinfo=UTC))


def bar(day, open_, high, low, close, volume=10000):
    return DailyBar("XYZ", datetime(2025, 1, day, 21, tzinfo=UTC), open_, high, low, close, volume)


def test_deterministic_next_session_simulation_and_ambiguity():
    bars = (bar(6, 100, 101, 99, 100), bar(7, 99, 105, 96, 102), bar(8, 102, 116, 94, 108))
    engine = HistoricalBacktester(BacktestPolicy(slippage_bps=Decimal("10")))
    first = engine.run(bars, (proposal(),), start=date(2025, 1, 6), end=date(2025, 1, 8))
    second = engine.run(bars, (proposal(),), start=date(2025, 1, 6), end=date(2025, 1, 8))
    assert first.run_id == second.run_id
    assert first.fills[0].session == date(2025, 1, 7)
    assert first.ambiguities and first.ambiguities[0].endswith("ADVERSE_FIRST applied.")
    assert first.metrics.starting_equity == Decimal("10000")


def test_zero_trade_run_metrics_are_undefined():
    result = HistoricalBacktester().run((), (), start=date(2025, 1, 6), end=date(2025, 1, 7))
    assert result.metrics.completed_trades == 0
    assert result.metrics.win_rate_pct is None and result.metrics.profit_factor is None


def test_proposal_is_not_submitted_before_its_decision_session():
    future = replace(proposal(), decision_at=datetime(2025, 1, 7, 22, tzinfo=UTC))
    result = HistoricalBacktester().run((bar(6, 100, 101, 99, 100), bar(7, 99, 101, 98, 100)),
        (future,), start=date(2025, 1, 6), end=date(2025, 1, 7))
    assert not result.orders and not result.fills


def test_trailing_reference_uses_momentum_and_never_loosens():
    from swing_trader.risk.position_management import PositionManager
    manager = PositionManager()
    reference, reason = manager.trailing_reference(rs_percentile=Decimal("85"), sma10=Decimal("101"),
        sma20=Decimal("99"), confirmed_swing_low=Decimal("98"))
    assert reference == Decimal("101") and "SMA10" in reason
    reference, _ = manager.trailing_reference(rs_percentile=Decimal("70"), sma10=Decimal("101"),
        sma20=Decimal("99"), confirmed_swing_low=Decimal("98"))
    assert reference == Decimal("98")


def test_daily_loss_latch_persists_and_cancels_pending_entry(tmp_path):
    calendar = __import__("exchange_calendars").get_calendar("XNYS")
    def candle(symbol, day, open_, high, low, close):
        at = calendar.session_close(f"2025-01-{day:02d}").to_pydatetime()
        return DailyBar(symbol, at, open_, high, low, close, 10000)
    first = replace(proposal(), quantity_requested=Decimal("30"), quantity_approved=Decimal("30"),
        planned_risk=Decimal("150"), decision_at=datetime(2025, 1, 6, 22, tzinfo=UTC))
    second = replace(first, symbol="ABC", entry=Decimal("50"), stop=Decimal("45"),
        target_2r=Decimal("60"), target_3r=Decimal("65"),
        decision_at=datetime(2025, 1, 7, 22, tzinfo=UTC))
    bars = (
        candle("XYZ", 6, 100, 101, 99, 100), candle("ABC", 6, 60, 61, 59, 60),
        candle("XYZ", 7, 100, 101, 99, 100), candle("ABC", 7, 60, 61, 59, 60),
        candle("XYZ", 8, 60, 70, 55, 65), candle("ABC", 8, 60, 61, 55, 60),
        candle("XYZ", 10, 65, 68, 64, 67), candle("ABC", 10, 45, 50, 44, 48),
    )
    risk_store = SQLitePortfolioRiskState(tmp_path / "risk-state.sqlite")
    risk_policy = PortfolioPolicy(max_aggregate_risk_pct=Decimal("3"),
        max_capital_exposure_pct=Decimal("80"), max_single_position_capital_pct=Decimal("40"))
    result = HistoricalBacktester(BacktestPolicy(slippage_bps=Decimal("10"))).run(
        bars, (first, second), start=date(2025, 1, 6), end=date(2025, 1, 10),
        portfolio_policy=risk_policy, risk_state_store=risk_store)
    assert any(event == "DAILY_LOSS_LIMIT_REACHED" for _, event in result.risk_events)
    latched_session = next(state for state in result.risk_states if state.session_date == date(2025, 1, 8))
    assert latched_session.daily_latched and latched_session.drawdown_latched
    assert latched_session.manual_review_required and risk_store.load().drawdown_latched
    pending = next(order for order in result.orders if order.symbol == "ABC")
    assert pending.status == "CANCELLED"
    assert not any(fill.symbol == "ABC" for fill in result.fills)
    assert any(fill.symbol == "XYZ" and "opening gap" in fill.reason for fill in result.fills)
