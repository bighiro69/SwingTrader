from __future__ import annotations

import json
import os
from pathlib import Path

import pandas as pd
import streamlit as st

from swing_trader.dashboard.data import (candidate_gate_rows, latest_candidate_scan,
    read_rows, resolve_database_path)

st.set_page_config(page_title="SwingTrader Research", layout="wide", initial_sidebar_state="expanded")
st.markdown("""
<style>
.stApp { background: #07130d; color: #e8f4ec; }
[data-testid="stSidebar"] { background: #0b1d13; }
[data-testid="stMetric"] { background: #10281a; border: 1px solid #1e5635; border-radius: 10px; padding: 10px; }
h1, h2, h3 { color: #73d99b !important; }
div[data-testid="stAlert"] { border-left-color: #5cc985; }
</style>
""", unsafe_allow_html=True)

st.title("SwingTrader Research")
st.caption("Research and simulation records only. This dashboard has no broker order controls.")

database_input = st.sidebar.text_input("Research SQLite database",
    os.environ.get("SWINGTRADER_DATABASE_PATH", "swing_trader.db"),
    key="research_database")
database_path = resolve_database_path(database_input)
st.sidebar.caption(f"Resolved path: {database_path}")
backtest_input = st.sidebar.text_input("Backtest SQLite database",
    os.environ.get("SWINGTRADER_BACKTEST_DATABASE_PATH", database_input),
    key="backtest_database")
backtest_path = resolve_database_path(backtest_input)
refresh = st.sidebar.button("Refresh data")
if refresh:
    st.rerun()


def db_rows(path: str | Path, table: str, query: str, params=(), *, optional=False):
    rows, error = read_rows(path, query, params, table=table, optional=optional)
    if error:
        st.warning(f"Could not read {Path(path).name}: {error}")
    return rows


def payload(row):
    try:
        return json.loads(row.get("result_payload") or row.get("payload") or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}


runs = db_rows(database_path, "daily_research_runs",
    "SELECT * FROM daily_research_runs ORDER BY session_date DESC LIMIT 1", optional=True)
latest_run = runs[0] if runs else None
scan_row, scan_error = latest_candidate_scan(database_path)
if scan_error:
    st.warning(f"Could not read {database_path.name}: {scan_error}")
scan = payload(scan_row) if scan_row else {}
candidates = scan.get("candidates", [])
decisions = db_rows(database_path, "trade_decisions",
    "SELECT * FROM trade_decisions ORDER BY decided_at DESC LIMIT 500", optional=True)
proposals = [row for row in decisions if row["kind"] == "proposal"]
outcomes = [row for row in decisions if row["kind"] == "outcome"]
regimes = db_rows(database_path, "market_regime_assessments",
    "SELECT * FROM market_regime_assessments ORDER BY as_of DESC LIMIT 1", optional=True)
regime = payload(regimes[0]) if regimes else {}
comparisons = db_rows(database_path, "trader_comparisons",
    "SELECT * FROM trader_comparisons ORDER BY rowid DESC LIMIT 500", optional=True)
snapshots = db_rows(database_path, "provider_snapshots",
    "SELECT * FROM provider_snapshots ORDER BY retrieved_at DESC LIMIT 500", optional=True)
notifications = db_rows(database_path, "research_notifications",
    "SELECT event_type, status, created_at, detail FROM research_notifications ORDER BY created_at DESC LIMIT 200", optional=True)
schedulers = db_rows(database_path, "research_scheduler_status",
    "SELECT * FROM research_scheduler_status WHERE id=1", optional=True)

cols = st.columns(5)
cols[0].metric("Daily run", latest_run["status"] if latest_run else "Not run")
cols[1].metric("Candidates", len(candidates))
cols[2].metric("Qualified", sum(item.get("status") == "QUALIFIED" for item in candidates))
cols[3].metric("Hypothetical proposals", len(proposals))
cols[4].metric("Market regime", regime.get("classification", "INDETERMINATE"))

if latest_run:
    st.caption(f"Session {latest_run['session_date']} · run {latest_run['run_id']} · updated {latest_run['updated_at']}")
else:
    st.info("No daily research run has been persisted. Run `swing-trader-research` after the XNYS close.")

tabs = st.tabs(["Candidates", "Proposals & outcomes", "Trader overlap", "Backtests", "Coverage & health"])

with tabs[0]:
    st.subheader("Candidate ranking")
    if scan.get("dataset_feed", "").lower() == "iex":
        st.warning("IEX is exchange-specific, not consolidated market volume. Volume-dependent VCP scoring is indeterminate and cannot qualify a candidate or confirm a breakout.")
    if not candidates:
        st.info("No persisted candidate scan is available.")
    else:
        table = []
        for item in candidates:
            score = item.get("technical_score", {})
            table.append({"Rank": item.get("rank"), "Symbol": item.get("symbol"),
                "Status": item.get("status"), "Score": score.get("score"),
                "RS percentile": item.get("relative_strength", {}).get("percentile"),
                "Failed gates": ", ".join(item.get("failed_requirements", [])),
                "Indeterminate gates": ", ".join(item.get("indeterminate_requirements", []))})
        st.dataframe(pd.DataFrame(table), width="stretch", hide_index=True,
            alt="All persisted candidate evaluations with qualification status and failed or indeterminate gates")
        all_gates = [{"Symbol": item.get("symbol"), **gate}
            for item in candidates for gate in candidate_gate_rows(item)]
        st.dataframe(pd.DataFrame(all_gates), width="stretch", hide_index=True,
            alt="Gate results, values and explanations for every persisted candidate")
        for item in candidates:
            with st.expander(f"{item.get('symbol')} · {item.get('status')} — qualification evidence"):
                st.write(item.get("explanation", ""))
                st.write("**Failed:** " + (", ".join(item.get("failed_requirements", [])) or "None"))
                st.write("**Indeterminate:** " + (", ".join(item.get("indeterminate_requirements", [])) or "None"))
                gates = candidate_gate_rows(item)
                st.dataframe(pd.DataFrame(gates), width="stretch", hide_index=True,
                    alt=f"Gate results and explanations for {item.get('symbol')} candidate")
                criteria = item.get("fundamental_criteria", [])
                if criteria:
                    st.dataframe(pd.DataFrame(criteria), width="stretch", hide_index=True,
                        alt=f"Fundamental criteria for {item.get('symbol')} candidate")
                st.json({"universe": item.get("universe"), "trend": item.get("trend_template"),
                    "relative_strength": item.get("relative_strength"), "VCP": item.get("vcp"),
                    "technical_score": item.get("technical_score"), "freshness": item.get("freshness")})

with tabs[1]:
    st.subheader("Hypothetical proposals")
    st.caption("Proposals are stored decisions, not orders or fills. The workflow records blocked proposals and gate reasons.")
    if proposals:
        display = []
        for row in proposals:
            doc = payload(row)
            proposal = doc.get("proposal", {})
            display.append({"Time": row["decided_at"], "Symbol": row["symbol"],
                "Actionable": proposal.get("actionable", False), "Signal": proposal.get("signal_status"),
                "Entry": proposal.get("entry"), "Stop": proposal.get("stop"),
                "Quantity": proposal.get("quantity_approved"), "Reasons": "; ".join(proposal.get("reasons", []))})
        st.dataframe(pd.DataFrame(display), width="stretch", hide_index=True,
            alt="Persisted hypothetical proposals and their non-actionable reasons")
    else:
        st.info("No hypothetical proposals have been stored.")
    st.subheader("Daily hypothetical position state")
    st.caption("The daily research runner does not treat proposals as fills and therefore maintains no filled position book. Simulated positions are available per backtest below.")
    st.subheader("Subsequent outcomes")
    st.write("Outcome rows are appended by later research runs. They describe subsequent market paths and never imply a fill.")
    if outcomes:
        st.dataframe(pd.DataFrame([{"Symbol": row["symbol"], "Time": row["decided_at"], **payload(row)} for row in outcomes]), width="stretch", hide_index=True,
            alt="Subsequent price-path observations for earlier proposals")
    else:
        st.caption("No subsequent outcome observations recorded.")

with tabs[2]:
    st.subheader("Observation-only trader comparisons")
    st.caption("External observations do not change ranking or qualification. Post-signal publications are excluded from as-of variant eligibility.")
    if comparisons:
        rows = []
        for row in comparisons:
            doc = payload(row)
            rows.append({"Run": row.get("run_id"), "Symbol": row.get("symbol"),
                "Trader": row.get("trader_id"), "As-of eligible": bool(row.get("usable_for_asof")),
                "Regime": row.get("market_regime"), "Observation": doc.get("external_observation_id"),
                "Return %": doc.get("subsequent_return_pct"), "MFE %": doc.get("maximum_favorable_excursion_pct"),
                "MAE %": doc.get("maximum_adverse_excursion_pct"), "Limit": doc.get("outcome_limitation")})
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True,
            alt="Observation-only external trader candidate comparisons")
    else:
        st.info("No persisted candidate overlaps.")

with tabs[3]:
    st.subheader("Historical backtests")
    bt_rows = db_rows(backtest_path, "backtest_runs",
        "SELECT run_id, payload FROM backtest_runs ORDER BY rowid DESC LIMIT 100", optional=True)
    if bt_rows:
        values = []
        for row in bt_rows:
            doc = json.loads(row["payload"])
            metrics = doc.get("metrics", {})
            values.append({"Run": row["run_id"], "Status": doc.get("status"),
                "Start": doc.get("start_date"), "End": doc.get("end_date"),
                "Return %": metrics.get("total_return_pct"), "Max drawdown %": metrics.get("maximum_drawdown_pct"),
                "Trades": metrics.get("completed_trades"), "Benchmark %": metrics.get("benchmark_return_pct"),
                "Regime configuration": ", ".join(doc.get("market_regime_configurations", ())) or "exact_index"})
        st.dataframe(pd.DataFrame(values), width="stretch", hide_index=True,
            alt="Historical backtest runs with return, drawdown, trades and benchmark results")
        exact = next((item for item in values if item["Regime configuration"] == "exact_index"), None)
        proxy = next((item for item in values if "sip_proxy_research" in item["Regime configuration"]), None)
        if exact and proxy:
            st.subheader("Exact-index vs proxy research runs")
            st.dataframe(pd.DataFrame([{"Configuration": name, "Run": item["Run"],
                "Return %": item["Return %"], "Max drawdown %": item["Max drawdown %"],
                "Trades": item["Trades"], "Benchmark %": item["Benchmark %"]}
                for name, item in (("Exact SPX/NDX", exact), ("SPY/QQQ research proxy", proxy))]),
                width="stretch", hide_index=True, alt="Separate exact-index and research-proxy backtest outcomes")
        selected = st.selectbox("Inspect backtest run", [row["run_id"] for row in bt_rows])
        chosen = next(row for row in bt_rows if row["run_id"] == selected)
        chosen_doc = json.loads(chosen["payload"])
        st.json(chosen_doc)
        open_positions = [item for item in chosen_doc.get("positions", [])
            if item.get("status") not in ("CLOSED", "CANCELLED") and float(item.get("remaining_quantity", 0)) > 0]
        st.subheader("Open simulated positions")
        if open_positions:
            st.dataframe(pd.DataFrame(open_positions), width="stretch", hide_index=True,
                alt="Open simulated positions in the selected historical backtest")
        else:
            st.caption("This run has no open simulated positions.")
    else:
        st.info("No persisted backtest runs found in the selected database.")
    st.caption("Backtest trades are simulated results, separate from daily hypothetical proposals and any broker account.")
    st.subheader("Exploratory component research")
    st.caption("These results describe associations among completed simulated trades. They do not report omitted qualification gates as passed and are not complete strategy backtests.")
    study_rows = db_rows(backtest_path, "component_research_runs",
        "SELECT study_id, payload FROM component_research_runs ORDER BY rowid DESC LIMIT 20", optional=True)
    if not study_rows:
        st.info("No component studies are persisted. Run the component-study command on two independent SIP backtests.")
    else:
        selected_study = st.selectbox("Component study", [row["study_id"] for row in study_rows], key="component_study_id")
        study = json.loads(next(row["payload"] for row in study_rows if row["study_id"] == selected_study))
        cohort = study.get("cohort", {})
        st.write(f"**{cohort.get('name', 'Cohort')}** · {cohort.get('source_description', '')} · {len(cohort.get('symbols', []))} selected symbols")
        if cohort.get("current_watchlist"):
            st.warning("Potential survivorship bias: this current watchlist is applied to historical bars; delisted and former constituents are absent.")
        st.caption(f"Development: {study.get('development_range')} · out of sample: {study.get('out_of_sample_range')} · SIP split-adjusted · exploratory only")
        st.caption(study.get("component_bin_policy", "Component buckets are descriptive research labels."))
        st.caption(f"Source portfolio max drawdown: development {study.get('development_source_portfolio_drawdown_pct')}% · "
            f"out of sample {study.get('out_of_sample_source_portfolio_drawdown_pct')}%. These belong to the full source simulations, not the selected component cohort.")
        for period_label, key in (("Development", "development"), ("Out of sample", "out_of_sample")):
            st.markdown(f"**{period_label}**")
            metrics = study.get(key, [])
            if metrics:
                frame = pd.DataFrame([{"Component": item["dimension"], "Cohort": item["category"],
                    "Trades": item["trades"], "Valid returns": item["sample_size"],
                    "Win rate %": item["win_rate_pct"], "Mean return %": item["mean_return_pct"],
                    "Median %": item["median_return_pct"], "P25 %": item["p25_return_pct"],
                    "P75 %": item["p75_return_pct"], "Expectancy %": item["expectancy_pct"],
                    "Matched SPY mean %": item["mean_spy_return_pct"],
                    "Excess vs SPY %": item["mean_excess_vs_spy_pct"],
                    "Trade-sequence DD %": item["sequential_drawdown_pct"],
                    "Open excluded": item["open_trades_excluded"],
                    "Unavailable features": item["unavailable_feature_count"]} for item in metrics])
                st.dataframe(frame, width="stretch", hide_index=True,
                    alt=f"{period_label} component outcome sample counts, return distribution, expectancy, matched SPY and non-portfolio drawdown")
            else:
                st.info(f"No completed cohort trades in the {period_label.lower()} period.")
        dimensions = sorted({item.get("dimension") for key in ("development", "out_of_sample")
            for item in study.get(key, []) if item.get("mean_return_pct") is not None})
        if dimensions:
            chosen_dimension = st.selectbox("Chart component", dimensions, key="component_dimension")
            chart_rows = []
            for period_label, key in (("Development", "development"), ("Out of sample", "out_of_sample")):
                for item in study.get(key, []):
                    if item.get("dimension") == chosen_dimension and item.get("mean_return_pct") is not None:
                        chart_rows.append({"Period · cohort": f"{period_label} · {item['category']}",
                            "Mean trade return %": float(item["mean_return_pct"]),
                            "Matched SPY return %": float(item["mean_spy_return_pct"]) if item.get("mean_spy_return_pct") is not None else None})
            chart_data = pd.DataFrame(chart_rows)
            st.echarts_chart({"dataset": {"source": chart_data},
                "xAxis": {"type": "category", "axisLabel": {"rotate": 25}},
                "yAxis": {"type": "value", "name": "Mean return (%)"},
                "series": [
                    {"type": "bar", "name": "Mean trade return %", "encode": {"x": "Period · cohort", "y": "Mean trade return %"}, "itemStyle": {"color": "#49b675"}},
                    {"type": "bar", "name": "Matched SPY return %", "encode": {"x": "Period · cohort", "y": "Matched SPY return %"}, "itemStyle": {"color": "#81978a"}},
                ], "legend": {"bottom": 0}, "tooltip": {"trigger": "axis"},
                "grid": {"left": 55, "right": 15, "bottom": 85}}, height=380,
                key="component_returns_chart", alt=f"Mean simulated trade return versus matched-period SPY return by {chosen_dimension} cohort in development and out-of-sample ranges")
        st.markdown("**Gate and data limitations**")
        st.write({name: status for name, status in study.get("authorization_gate_status", {}).items()})
        for limitation in study.get("limitations", []):
            st.caption("• " + limitation)

with tabs[4]:
    st.subheader("Market regime")
    if regime:
        st.caption(f"Configuration: {regime.get('reference_configuration', 'exact_index')} · "
            f"research only: {bool(regime.get('research_only', False))} · assessed {regime.get('as_of', 'unknown time')}")
        regime_cols = st.columns(3)
        regime_cols[0].metric("Assessment", regime.get("classification", "INDETERMINATE"))
        regime_cols[1].metric("Breadth gate", regime.get("breadth_status", "INDETERMINATE"))
        regime_cols[2].metric("VIX gate", regime.get("vix_status", "INDETERMINATE"))
        index_rows = [{"Reference": item.get("symbol"), "Assessment": item.get("status"),
            "Explanation": item.get("explanation")} for item in regime.get("index_assessments", [])]
        if index_rows:
            st.dataframe(pd.DataFrame(index_rows), width="stretch", hide_index=True,
                alt="Market index reference assessments and explanations")
        st.write(regime.get("explanation", ""))
        if regime.get("data_quality"):
            st.warning("; ".join(regime["data_quality"]))
    else:
        st.info("No persisted market regime assessment.")
    st.subheader("Data coverage and source snapshots")
    if latest_run:
        result_doc = json.loads(latest_run["payload"]) if latest_run.get("payload") else {}
        coverage = result_doc.get("market_references", {})
        st.caption(f"Feed: {result_doc.get('feed', 'unknown').upper()} · scan: {result_doc.get('scan_status', 'unknown')} · "
            f"evidence available at {result_doc.get('decision_available_at', 'unknown')} · "
            f"configured delay {result_doc.get('configured_delay_seconds', 0)} seconds")
        cov_cols = st.columns(3)
        cov_cols[0].metric("Volume coverage", "SIP consolidated" if result_doc.get("feed", "").lower() == "sip" else "IEX / incomplete")
        cov_cols[1].metric("Symbols with session bars", len((result_doc.get("volume_coverage", "").split(": ")[-1]).split(", ")) if "retrieved:" in result_doc.get("volume_coverage", "") else "Unavailable")
        cov_cols[2].metric("Market reference inputs", len(coverage.get("observations", [])))
        if result_doc.get("issues"):
            st.warning("; ".join(result_doc["issues"]))
    if snapshots:
        st.dataframe(pd.DataFrame([{"Kind": row["snapshot_kind"], "Provider": row["provider"],
            "Retrieved": row["retrieved_at"], "Scope": row["coverage_scope"]} for row in snapshots]),
            width="stretch", hide_index=True, alt="Provider snapshots and their retrieval times")
    else:
        st.caption("No provider snapshots are stored.")
    reference_snapshots = db_rows(database_path, "provider_snapshots",
        "SELECT payload_json FROM provider_snapshots WHERE snapshot_kind='market_reference_observations' "
        "ORDER BY retrieved_at DESC LIMIT 1", optional=True)
    if reference_snapshots:
        st.subheader("Observation-only market references")
        try:
            reference_report = json.loads(reference_snapshots[0]["payload_json"])
            st.caption("Zero technical-score points and no additional qualification gate. Participation below covers only verified eligible watchlist members; it is not complete market breadth.")
            report_cols = st.columns(3)
            report_cols[0].metric("Reference agreement", reference_report.get("agreement", "INDETERMINATE"))
            vol = reference_report.get("spy_realized_volatility_20d_annualized_pct")
            report_cols[1].metric("SPY realized volatility", f"{float(vol):.2f}% annualized" if vol is not None else "Unavailable")
            report_cols[2].metric("Daily returns", reference_report.get("spy_volatility_returns", 0))
            participation = reference_report.get("participation", {})
            participation_rows = []
            for key, metric in participation.items():
                participation_rows.append({"Metric": metric.get("label", key),
                    "Population": metric.get("population", ""),
                    "Covered / eligible": f"{metric.get('covered_members', 0)} / {metric.get('eligible_denominator', 0)}",
                    "Coverage %": metric.get("coverage_pct"),
                    "Above moving average": f"{metric.get('above_count', 0)} / {metric.get('covered_members', 0)}",
                    "Participation %": metric.get("participation_pct"),
                    "Contributing instruments": ", ".join(metric.get("contributing_symbols", [])),
                    "Above instruments": ", ".join(metric.get("above_symbols", [])),
                    "Unavailable": ", ".join(metric.get("unavailable_symbols", []))})
            if participation_rows:
                st.dataframe(pd.DataFrame(participation_rows), width="stretch", hide_index=True,
                    alt="Participation metrics with explicit eligible denominator, coverage and contributing instruments")
            rotation = reference_report.get("sector_rotation_63d", [])
            if rotation:
                rotation_df = pd.DataFrame([{"Sector ETF": row[0], "Excess return vs SPY (%)": float(row[1])} for row in rotation])
                st.echarts_chart({"dataset": {"source": rotation_df},
                    "xAxis": {"type": "category", "axisLabel": {"rotate": 30}},
                    "yAxis": {"type": "value", "name": "63-session excess return (%)"},
                    "series": [{"type": "bar", "encode": {"x": "Sector ETF", "y": "Excess return vs SPY (%)"}, "itemStyle": {"color": "#49b675"}}],
                    "tooltip": {"trigger": "axis"}, "grid": {"left": 55, "right": 15, "bottom": 55}},
                    height=340, key="sector_rotation", alt="Sector ETF 63-session excess returns versus SPY, strongest sector at the top")
            st.caption(f"SPY volatility is sample standard deviation of the latest 20 daily close-to-close returns, annualized by √252. As of {reference_report.get('spy_volatility_as_of', 'unknown')}; observation only and not a VIX substitute.")
            observations = reference_report.get("observations", [])
            if observations:
                st.dataframe(pd.DataFrame(observations), width="stretch", hide_index=True,
                    alt="Observation-only IWM, RSP and configured sector ETF relative strength and trend measurements")
        except (TypeError, json.JSONDecodeError):
            st.warning("Stored market-reference snapshot could not be decoded.")
    st.subheader("Rejection summary")
    if latest_run and latest_run.get("payload"):
        result_doc = json.loads(latest_run["payload"])
        rejection_summary = result_doc.get("rejection_summary", {})
        status_cols = st.columns(3)
        for column, label, key in zip(status_cols, ("Qualified", "Rejected", "Indeterminate"),
            ("qualified", "rejected", "indeterminate")):
            column.metric(label, rejection_summary.get(key, 0))
        reasons = []
        for category, mapping in (("Strategy failure", rejection_summary.get("strategy_failure_counts", {})),
            ("Missing data / indeterminate", rejection_summary.get("missing_data_or_indeterminate_counts", {}))):
            reasons.extend({"Category": category, "Gate / reason": reason, "Candidates": count}
                for reason, count in mapping.items())
        if reasons:
            st.dataframe(pd.DataFrame(reasons).sort_values(["Category", "Candidates"], ascending=[True, False]),
                width="stretch", hide_index=True, alt="Aggregated candidate rejection reasons split between strategy failures and missing evidence")
    st.subheader("Scheduling status")
    if schedulers:
        st.json(schedulers[0])
    else:
        st.info("Scheduler is not configured or has not reported a heartbeat. Scheduling is opt-in.")
    st.subheader("Notification health")
    if notifications:
        counts = {}
        for item in notifications:
            key = f"{item['event_type']} · {item['status']}"
            counts[key] = counts.get(key, 0) + 1
        st.json(counts)
        st.dataframe(pd.DataFrame(notifications), width="stretch", hide_index=True,
            alt="Recent deduplicated Telegram notification delivery states")
    else:
        st.caption("No notification attempts are recorded. Telegram is disabled until both bot token and chat ID are configured.")
    st.subheader("System health")
    health = {"database_exists": database_path.exists(),
        "latest_daily_run_status": latest_run.get("status") if latest_run else "NOT_RUN",
        "daily_run_error_type": latest_run.get("error_type") if latest_run else None,
        "paper_or_live_orders_in_dashboard": False,
        "dashboard_mode": "observation and persisted research only"}
    st.json(health)
