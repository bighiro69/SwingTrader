from datetime import date
from decimal import Decimal

from swing_trader.risk import (
    EarningsCalendar, EarningsRecord, PortfolioRiskEngine, PortfolioRiskState,
    SQLitePortfolioRiskState,
)


def test_earnings_restriction_and_unknown_schedule():
    evaluator = EarningsCalendar()
    record = EarningsRecord("XYZ", date(2025, 1, 17), "BMO", "fixture", "e1", True)
    decision = evaluator.evaluate("XYZ", date(2025, 1, 10), (record,))
    assert not decision.clear and decision.sessions_until <= 5
    assert not evaluator.evaluate("XYZ", date(2025, 1, 10), ()).clear


def test_portfolio_latch_persists_and_requires_review(tmp_path):
    store = SQLitePortfolioRiskState(tmp_path / "risk.sqlite")
    engine = PortfolioRiskEngine(store=store)
    initial = PortfolioRiskState(date(2025, 1, 10), Decimal("10000"), Decimal("10000"))
    result = engine.assess(initial, as_of=date(2025, 1, 10), equity=Decimal("8900"),
        realized_pnl=Decimal("-600"), unrealized_pnl=Decimal("-500"), external_flows=Decimal("0"),
        open_positions=2, pending_entries=0, industry_counts={}, planned_downside=Decimal("100"),
        capital_exposure=Decimal("5000"), inputs_valid=True)
    assert result.block_new_entries
    assert result.state.drawdown_latched and store.load().drawdown_latched
