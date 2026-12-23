from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from streamlit.testing.v1 import AppTest

from swing_trader.dashboard.data import (candidate_gate_rows, latest_candidate_scan,
    read_rows, resolve_database_path)


APP_PATH = Path(__file__).resolve().parents[1] / "src/swing_trader/dashboard/app.py"


def _seed_dashboard_db(path: Path) -> list[dict]:
    candidates = [
        {"symbol": "AAA", "status": "QUALIFIED", "rank": 1,
         "explanation": "All qualification gates pass.", "failed_requirements": [],
         "indeterminate_requirements": [], "universe": {"checks": [{"name": "asset_listing",
            "status": "PASS", "value": "active", "threshold": "active", "explanation": "Listed."}]},
         "fundamental_criteria": [{"name": "eps_growth", "status": "PASS", "value": "30", "threshold": "25", "explanation": "Growth passed."}],
         "trend_template": {"conditions": []}, "relative_strength": {"status": "PASS", "percentile": 91},
         "vcp": {"status": "PASS", "confidence": 80}, "technical_score": {"complete": True, "score": 82},
         "freshness": {"status": "PASS", "issues": []}},
        {"symbol": "BBB", "status": "REJECTED", "rank": None,
         "explanation": "Required trend condition failed.", "failed_requirements": ["trend_template"],
         "indeterminate_requirements": [], "universe": {"checks": []}, "fundamental_criteria": [],
         "trend_template": {"conditions": [{"name": "price_above_sma_50", "status": "FAIL",
            "value": 9, "threshold": 10, "explanation": "Price is below SMA50."}]},
         "relative_strength": {"status": "PASS", "percentile": 84}, "vcp": {"status": "PASS"},
         "technical_score": {"complete": True, "score": 77}, "freshness": {"status": "PASS", "issues": []}},
        {"symbol": "CCC", "status": "INDETERMINATE", "rank": None,
         "explanation": "Classification and RS data are unavailable.", "failed_requirements": [],
         "indeterminate_requirements": ["classification", "relative_strength"],
         "universe": {"checks": [{"name": "classification", "status": "INDETERMINATE",
            "explanation": "No point-in-time classification."}]}, "fundamental_criteria": [],
         "trend_template": {"conditions": []}, "relative_strength": {"status": "INDETERMINATE",
            "explanation": "Eligible universe unavailable."}, "vcp": {"status": "INDETERMINATE"},
         "technical_score": {"complete": False, "score": None}, "freshness": {"status": "INDETERMINATE", "issues": []}},
    ]
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE daily_research_runs (session_date TEXT, run_id TEXT, status TEXT, updated_at TEXT, payload TEXT)")
        connection.execute("CREATE TABLE analysis_scan_results (scan_id TEXT, scanned_at TEXT, as_of TEXT, status TEXT, result_payload TEXT)")
        connection.execute("INSERT INTO daily_research_runs VALUES (?, ?, ?, ?, ?)",
            ("2026-12-22", "daily-2026-12-22", "COMPLETE", "2026-12-22T22:00:00Z",
             json.dumps({"scan_id": "scan-1"})))
        connection.execute("INSERT INTO analysis_scan_results VALUES (?, ?, ?, ?, ?)",
            ("scan-1", "2026-12-22T21:50:00Z", "2026-12-22T21:48:00Z", "PARTIAL",
             json.dumps({"scan_id": "scan-1", "dataset_feed": "sip", "candidates": candidates})))
    return candidates


def test_read_only_dashboard_query_handles_optional_legacy_table(tmp_path):
    path = tmp_path / "legacy.sqlite"
    _seed_dashboard_db(path)

    rows, error = read_rows(path, "SELECT * FROM trader_comparisons", table="trader_comparisons", optional=True)
    assert rows == [] and error is None
    scan, error = latest_candidate_scan(path)
    assert error is None and scan is not None
    assert len(json.loads(scan["result_payload"])["candidates"]) == 3


def test_dashboard_resolves_project_relative_path_and_reports_real_sqlite_error(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    target = root / "datasets" / "daily.sqlite"
    target.parent.mkdir()
    _seed_dashboard_db(target)

    assert resolve_database_path("datasets/daily.sqlite", project_root=root,
        cwd=tmp_path / "elsewhere") == target
    rows, error = read_rows(target, "SELECT missing_column FROM analysis_scan_results",
        table="analysis_scan_results")
    assert rows == [] and error == "no such column: missing_column"


def test_dashboard_renders_all_existing_candidate_statuses_and_gate_explanations(tmp_path):
    path = tmp_path / "research.sqlite"
    expected = _seed_dashboard_db(path)

    app = AppTest.from_file(str(APP_PATH)).run()
    assert not app.exception
    app.text_input(key="research_database").set_value(str(path)).run()

    assert not app.exception
    assert not app.warning
    table = app.dataframe[0].value
    assert len(table) == 3
    assert set(table["Symbol"]) == {item["symbol"] for item in expected}
    assert set(table["Status"]) == {"QUALIFIED", "REJECTED", "INDETERMINATE"}
    gate_table = app.dataframe[1].value
    assert "price_above_sma_50" in set(gate_table["Gate"])
    assert "classification" in set(gate_table["Gate"])
    assert "Price is below SMA50." in set(gate_table["Explanation"])
    assert "No point-in-time classification." in set(gate_table["Explanation"])


def test_gate_flattening_keeps_fail_and_indeterminate_evidence_visible():
    rows = candidate_gate_rows({"symbol": "XYZ", "status": "REJECTED",
        "explanation": "Failed and missing inputs.", "failed_requirements": ["trend"],
        "indeterminate_requirements": ["fundamentals"], "universe": {"checks": []},
        "fundamental_criteria": [], "trend_template": {"conditions": []},
        "relative_strength": {"status": "INDETERMINATE"}, "vcp": {"status": "INDETERMINATE"},
        "technical_score": {"complete": False}, "freshness": {"status": "PASS"}})
    assert {row["Result"] for row in rows} >= {"FAIL", "INDETERMINATE"}
    assert {row["Gate"] for row in rows} >= {"trend", "fundamentals"}


def test_dashboard_renders_component_study_samples_and_gate_limitations(tmp_path):
    path = tmp_path / "component.sqlite"
    payload = {"study_id": "study-1", "cohort": {"name": "Test cohort", "symbols": ["AAA"],
            "source_description": "Explicit fixture", "current_watchlist": True},
        "development_range": ["2020-01-01", "2020-12-31"],
        "out_of_sample_range": ["2021-01-01", "2021-12-31"],
        "development_source_portfolio_drawdown_pct": "8",
        "out_of_sample_source_portfolio_drawdown_pct": "9",
        "development": [{"dimension": "entry_strategy", "category": "BREAKOUT", "trades": 3,
            "sample_size": 3, "win_rate_pct": "66.6", "mean_return_pct": "2", "median_return_pct": "1",
            "p25_return_pct": "-1", "p75_return_pct": "4", "expectancy_pct": "2",
            "mean_spy_return_pct": "1", "median_spy_return_pct": "1", "mean_excess_vs_spy_pct": "1",
            "sequential_drawdown_pct": "3", "open_trades_excluded": 1, "unavailable_feature_count": 0}],
        "out_of_sample": [], "authorization_gate_status": {"fundamentals": "NOT_REEVALUATED_BY_COMPONENT_STUDY"},
        "limitations": ["Exploratory only"]}
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE component_research_runs (study_id TEXT, payload TEXT)")
        connection.execute("INSERT INTO component_research_runs VALUES (?, ?)", ("study-1", json.dumps(payload)))
    app = AppTest.from_file(str(APP_PATH)).run()
    app.text_input(key="backtest_database").set_value(str(path)).run()
    assert not app.exception
    assert any("BREAKOUT" in str(frame.value) for frame in app.dataframe)
