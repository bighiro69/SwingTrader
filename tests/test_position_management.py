from datetime import date, datetime, timezone
from decimal import Decimal

from swing_trader.risk import (
    ExecutionEvent, PositionManager, SQLitePositionRepository,
)
from swing_trader.storage import SQLiteDatabase

NOW = datetime(2025, 1, 10, 22, tzinfo=timezone.utc)


def opened():
    manager = PositionManager()
    position = manager.from_proposal("p1", type("P", (), {"actionable": True, "entry": Decimal("100"),
        "stop": Decimal("95"), "symbol": "XYZ", "quantity_approved": Decimal("9")})())
    position = manager.apply_fill(position, ExecutionEvent("b1", NOW, "BUY", Decimal("4"), Decimal("100"), Decimal("1")))
    position = manager.apply_fill(position, ExecutionEvent("b2", NOW, "BUY", Decimal("5"), Decimal("102"), Decimal("1")), finalize_entry=True)
    return manager, position


def test_partial_entry_weighted_average_targets_and_final_exit(tmp_path):
    manager, position = opened()
    assert position.average_entry == Decimal(910) / Decimal(9)
    assert abs(position.actual_initial_risk - Decimal(55)) < Decimal("1e-20")
    targets = manager.targets(position, NOW)
    assert targets[0].price == position.average_entry + Decimal(2) * (position.average_entry - Decimal(95))
    position = manager.apply_fill(position, ExecutionEvent("sell1", NOW, "SELL", Decimal(3), Decimal(113), Decimal(1)))
    position = manager.apply_fill(position, ExecutionEvent("sell2", NOW, "SELL", Decimal(3), Decimal(119), Decimal(1)))
    position = manager.apply_fill(position, ExecutionEvent("sell3", NOW, "SELL", Decimal(3), Decimal(110), Decimal(1)))
    expected_net = Decimal(3) * (Decimal(113) + Decimal(119) + Decimal(110)) - Decimal(910) - Decimal(5)
    assert position.status.value == "CLOSED" and abs(position.realized_net_pnl - expected_net) < Decimal("1e-20")
    assert abs(manager.combined_r(position, Decimal(110)) - expected_net / position.actual_initial_risk) < Decimal("1e-20")
    repo = SQLitePositionRepository(SQLiteDatabase(f"sqlite:///{tmp_path / 'positions.db'}"))
    repo.append(position, "close-1", "CLOSE_FILL", NOW, {"fill": "sell3"})
    assert repo.load(position.position_id) == position


def test_stop_never_loosened_and_gap_stop_intention():
    manager, position = opened()
    tighter, intent = manager.tighten_stop(position, Decimal("99"), Decimal("105"), NOW,
        reliable=True, explanation="completed SMA reference")
    same, no_intent = manager.tighten_stop(tighter, Decimal("98"), Decimal("105"), NOW,
        reliable=True, explanation="would loosen")
    assert same.current_stop == Decimal("99") and intent and no_intent is None
