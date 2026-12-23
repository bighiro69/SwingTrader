from datetime import date, datetime, timezone
from decimal import Decimal

import exchange_calendars as xcals
import pytest
import hashlib
import json
import sqlite3

from swing_trader.backtest.component_cli import main as component_cli
from swing_trader.backtest.component_research import (
    ComponentResearchAnalyzer, ResearchCohort, SQLiteComponentStudyRepository,
)
from swing_trader.data.historical_bars import DailyBar

UTC = timezone.utc


def _run(run_id, start, end, trades):
    return {"run_id": run_id, "start": start.isoformat(), "end": end.isoformat(), "trades": trades,
        "data_quality": ["sample provenance incomplete"], "metrics": {"max_drawdown_pct": "12"}}


def _trade(symbol, entry, exit_, pnl, strategy, vcp, rs):
    return {"symbol": symbol, "entry_session": entry.isoformat(), "exit_session": exit_.isoformat(),
        "quantity": "10", "average_entry": "100", "realized_net_pnl": str(pnl),
        "strategy": strategy, "vcp_confidence": str(vcp), "rs_percentile": str(rs)}


def test_component_study_reports_components_spy_and_explicit_gate_limitations(tmp_path):
    cal = xcals.get_calendar("XNYS")
    sessions = tuple(label.date() for label in cal.sessions_in_range("2023-01-03", "2025-01-15"))
    bars = []
    for symbol, drift in (("SPY", 0.04), ("AAA", 0.08), ("BBB", -0.02)):
        for index, session in enumerate(sessions):
            close = 100 + drift * index
            at = cal.session_close(session.isoformat()).to_pydatetime()
            bars.append(DailyBar(symbol, at, close, close + 1, close - 1, close, 100_000))
    dev_a, dev_b, test_a, test_b = sessions[-80], sessions[-75], sessions[-40], sessions[-35]
    dev = _run("dev-run", date(2024, 9, 1), date(2024, 10, 31), [
        _trade("AAA", dev_a, dev_b, "100", "BREAKOUT", 80, 92),
        _trade("BBB", dev_a, dev_b, "-50", "PULLBACK", 40, 68),
        {**_trade("AAA", dev_a, dev_b, "0", "BREAKOUT", 60, 85), "exit_session": None},
    ])
    oos = _run("oos-run", date(2024, 11, 1), date(2025, 1, 15), [
        _trade("AAA", test_a, test_b, "50", "PULLBACK", 76, 89),
    ])
    cohort = ResearchCohort("Current watchlist test", ("AAA", "BBB", "OMIT"),
        "Explicit small fixture cohort", current_watchlist=True)
    report = ComponentResearchAnalyzer().analyze(dev, oos, bars=bars, cohort=cohort,
        feed="sip", adjustment="split")
    strategy = next(row for row in report.development if row.dimension == "entry_strategy" and row.category == "BREAKOUT")
    assert strategy.trades == strategy.sample_size == 1
    assert strategy.mean_return_pct == Decimal("10")
    assert strategy.mean_spy_return_pct is not None
    assert strategy.mean_excess_vs_spy_pct is not None
    assert any(row.dimension == "relative_strength_percentile" for row in report.development)
    assert any(row.dimension == "spy_realized_volatility_20d" for row in report.development)
    assert any(row.dimension == "selected_cohort_participation_sma50" for row in report.development)
    assert report.out_of_sample_range == (date(2024, 11, 1), date(2025, 1, 15))
    assert all(value == "NOT_REEVALUATED_BY_COMPONENT_STUDY" for value in report.authorization_gate_status.values())
    assert any("SURVIVORSHIP BIAS" in value for value in report.limitations)

    repository = SQLiteComponentStudyRepository(str(tmp_path / "study.sqlite"))
    repository.persist(report)
    repository.persist(report)
    assert repository.list()[0]["study_id"] == report.study_id


def test_component_study_rejects_non_sip_and_overlapping_periods():
    cohort = ResearchCohort("fixed", ("AAA",), "supplied historic cohort")
    dev = _run("dev", date(2024, 1, 1), date(2024, 6, 30), [])
    oos = _run("oos", date(2024, 6, 1), date(2024, 12, 31), [])
    with pytest.raises(ValueError, match="nonoverlapping"):
        ComponentResearchAnalyzer().analyze(dev, oos, bars=(), cohort=cohort, feed="sip", adjustment="split")
    oos["start"] = "2024-07-01"
    with pytest.raises(ValueError, match="SIP"):
        ComponentResearchAnalyzer().analyze(dev, oos, bars=(), cohort=cohort, feed="iex", adjustment="split")


def test_component_study_cli_validates_manifest_loads_two_runs_and_persists(tmp_path, capsys):
    candles_path = tmp_path / "candles.json"
    candle_data = []
    for index, session in enumerate((date(2024, 1, 2), date(2024, 7, 1), date(2025, 1, 2))):
        at = datetime.combine(session, datetime.min.time(), UTC).isoformat()
        candle_data.append({"symbol": "SPY", "timestamp": at, "open": 100 + index,
            "high": 102 + index, "low": 99 + index, "close": 101 + index, "volume": 1000})
    candles_path.write_text(json.dumps(candle_data), encoding="utf-8")
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps({"feed": "sip", "adjustment": "split",
        "content_hashes": {"candles.json": hashlib.sha256(candles_path.read_bytes()).hexdigest()}}), encoding="utf-8")
    cohort_path = tmp_path / "cohort.json"
    cohort_path.write_text(json.dumps({"name": "one", "symbols": ["AAA"], "source_description": "fixture"}), encoding="utf-8")
    db_path = tmp_path / "runs.sqlite"
    with sqlite3.connect(db_path) as connection:
        connection.execute("CREATE TABLE backtest_runs (run_id TEXT, input_hash TEXT, payload TEXT)")
        for run_id, start, end in (("dev", "2024-01-01", "2024-06-30"), ("oos", "2024-07-01", "2024-12-31")):
            run = {"run_id": run_id, "start": start, "end": end, "trades": [],
                "data_quality": [], "policy": {"strict_pit": False}, "metrics": {"max_drawdown_pct": "0"}}
            connection.execute("INSERT INTO backtest_runs VALUES (?, ?, ?)", (run_id, run_id, json.dumps(run)))
    result_path = tmp_path / "study.json"
    assert component_cli([str(candles_path), "--manifest", str(manifest_path),
        "--backtest-database", str(db_path), "--development-run", "dev",
        "--out-of-sample-run", "oos", "--cohort", str(cohort_path), "--output", str(result_path)]) == 0
    assert json.loads(result_path.read_text(encoding="utf-8"))["exploratory_only"] is True
    assert "NOT_REEVALUATED_BY_COMPONENT_STUDY" in capsys.readouterr().out
    assert SQLiteComponentStudyRepository(str(db_path)).list()
