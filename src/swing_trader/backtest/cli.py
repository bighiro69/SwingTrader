from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from typing import Any

import exchange_calendars as xcals

from swing_trader.analysis import (
    BreadthObservation, CompanyIdentifier, IndexMarketCondition, MarketRegimeEngine,
    MarketRegimePolicy, VIXObservation,
)
from swing_trader.analysis.pipeline import StockAnalysisPipeline
from swing_trader.backtest.engine import (
    BacktestPolicy, BacktestSessionServices, HistoricalBacktester,
    SQLiteBacktestRepository,
)
from swing_trader.data.historical_bars import DailyBar, HistoricalDataConfiguration
from swing_trader.fundamentals.models import CriterionStatus
from swing_trader.risk.portfolio import EarningsRecord, PortfolioPolicy
from swing_trader.risk.portfolio import SQLitePortfolioRiskState
from swing_trader.risk.trade_construction import (
    ConstructionPolicy, EntryStrategy, Proposal, SignalStatus,
)
from swing_trader.risk.workflow import CandidateTradeWorkflow, SQLiteTradeDecisionRepository
from swing_trader.screening.service import FundamentalScreeningService
from swing_trader.storage import (
    SQLiteAnalysisScanRepository, SQLiteDatabase, SQLiteFundamentalRepository,
    SQLiteHistoricalCandleRepository,
)
from swing_trader.universe import (
    AlpacaAssetRecord, MarketCapCategory, SecurityClassification, UniverseAssetBatch,
)


class _StaticUniverse:
    def __init__(self, assets: tuple[AlpacaAssetRecord, ...], retrieved_at: datetime):
        self.assets, self.retrieved_at = assets, retrieved_at

    def get_assets(self):
        return UniverseAssetBatch(self.assets, self.retrieved_at, True)


def _dt(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("session input timestamps must include a UTC offset")
    return parsed


def _dec(value: Any) -> Decimal:
    return Decimal(str(value))


def _load_proposals(path: str) -> tuple[Proposal, ...]:
    with open(path, encoding="utf-8") as source:
        records = json.load(source)
    return tuple(Proposal(
        symbol=row["symbol"], strategy=EntryStrategy(row["strategy"]),
        signal_status=SignalStatus(row["signal_status"]), actionable=bool(row["actionable"]),
        entry=_dec(row["entry"]) if row.get("entry") is not None else None,
        stop=_dec(row["stop"]) if row.get("stop") is not None else None,
        quantity_requested=_dec(row["quantity_requested"]), quantity_approved=_dec(row["quantity_approved"]),
        risk_budget=_dec(row["risk_budget"]), planned_risk=_dec(row["planned_risk"]),
        target_2r=_dec(row["target_2r"]) if row.get("target_2r") is not None else None,
        target_3r=_dec(row["target_3r"]) if row.get("target_3r") is not None else None,
        exit_2r_quantity=_dec(row["exit_2r_quantity"]), exit_3r_quantity=_dec(row["exit_3r_quantity"]),
        trailing_quantity=_dec(row["trailing_quantity"]), gates=tuple(tuple(x) for x in row.get("gates", ())),
        reasons=tuple(row.get("reasons", ())), decision_at=_dt(row["decision_at"]),
        hypothetical_only=bool(row.get("hypothetical_only", True))) for row in records)


def _run_integrated(bars: tuple[DailyBar, ...], input_path: str, database_path: str,
                    risk_state_path: str, start: date, end: date, policy: BacktestPolicy):
    with open(input_path, encoding="utf-8") as source:
        config = json.load(source)
    database = SQLiteDatabase(f"sqlite:///{Path(database_path).resolve()}")
    dataset = config.get("dataset", {})
    data_configuration = HistoricalDataConfiguration(
        provider=dataset.get("provider", "supplied"), feed=dataset.get("feed", "local"),
        adjustment=dataset.get("adjustment", "split"), timeframe=dataset.get("timeframe", "1Day"),
        availability_delay_seconds=dataset.get("availability_delay_seconds"))
    candles = SQLiteHistoricalCandleRepository(database, data_configuration)
    scans = SQLiteAnalysisScanRepository(database)
    decisions = SQLiteTradeDecisionRepository(database)
    fundamentals = FundamentalScreeningService(SQLiteFundamentalRepository(database))

    portfolio_data = config["portfolio_policy"]
    portfolio_policy = PortfolioPolicy(
        max_positions=int(portfolio_data.get("max_positions", 8)),
        max_per_industry=int(portfolio_data.get("max_per_industry", 2)),
        max_aggregate_risk_pct=_dec(portfolio_data["max_aggregate_risk_pct"]),
        max_capital_exposure_pct=_dec(portfolio_data["max_capital_exposure_pct"]),
        max_single_position_capital_pct=_dec(portfolio_data["max_single_position_capital_pct"]),
        daily_loss_limit_pct=_dec(portfolio_data.get("daily_loss_limit_pct", "2.5")),
        max_drawdown_pct=_dec(portfolio_data.get("max_drawdown_pct", "10")))
    construction_data = config.get("construction_policy", {})
    construction = ConstructionPolicy(
        atr_buffer_multiple=_dec(construction_data.get("atr_buffer_multiple", "0.5")),
        breakout_extension_pct=_dec(construction_data.get("breakout_extension_pct", "5")),
        pullback_extension_pct=_dec(construction_data.get("pullback_extension_pct", "2")),
        estimated_cost_per_share=_dec(construction_data.get("estimated_cost_per_share", "0.02")),
        slippage_per_share=_dec(construction_data.get("slippage_per_share", "0.03")),
        max_positions=portfolio_policy.max_positions, max_per_industry=portfolio_policy.max_per_industry,
        max_portfolio_risk_pct=portfolio_policy.max_aggregate_risk_pct,
        max_capital_exposure_pct=portfolio_policy.max_capital_exposure_pct,
        minimum_portfolio_risk_policy_configured=True)
    session_services = {}
    calendar = xcals.get_calendar("XNYS")
    for record in config["sessions"]:
        session = date.fromisoformat(record["date"])
        close_at = calendar.session_close(session.isoformat()).to_pydatetime()
        assets = tuple(AlpacaAssetRecord(item["symbol"], item.get("name", item["symbol"]),
            item.get("exchange"), item.get("asset_class", "us_equity"), item.get("status", "active"),
            item.get("tradable", True), _dt(item["retrieved_at"])) for item in record["assets"])
        classifications = {}
        for item in record.get("classifications", ()):
            category = MarketCapCategory(item.get("market_cap_category", "unknown"))
            symbol = item["symbol"]
            classifications[symbol] = SecurityClassification(symbol, item.get("individual_stock"),
                item.get("is_etf"), item.get("is_otc"), item.get("is_leveraged"), item.get("industry"),
                category, _dec(item["market_cap"]) if item.get("market_cap") is not None else None,
                item.get("provider"), item.get("source_id"),
                _dt(item["available_at"]) if item.get("available_at") else None)
        identifiers = {item["symbol"]: CompanyIdentifier(item["symbol"], item["cik"],
            item["provider"], item["source_id"], _dt(item["available_at"]))
            for item in record.get("company_identifiers", ())}
        regime_data = record["market_regime"]
        indices = tuple(IndexMarketCondition(item["symbol"], _dec(item["price"]), _dec(item["sma_50"]),
            _dec(item["sma_200"]), _dec(item["sma_50_slope_pct"]), _dec(item["sma_200_slope_pct"]),
            _dt(item["observed_at"]), item["source"], item["source_id"],
            _dt(item["available_at"]) if item.get("available_at") else None,
            bool(item.get("availability_verified", True))) for item in regime_data["indices"])
        breadth_data, vix_data = regime_data["breadth"], regime_data["vix"]
        breadth = BreadthObservation(_dec(breadth_data["percent_above_50_day"]),
            _dt(breadth_data["observed_at"]), breadth_data["source"], breadth_data["source_id"],
            _dt(breadth_data["available_at"]) if breadth_data.get("available_at") else None,
            bool(breadth_data.get("availability_verified", True)))
        vix = VIXObservation(_dec(vix_data["value"]), _dt(vix_data["observed_at"]),
            vix_data["source"], vix_data["source_id"],
            _dt(vix_data["available_at"]) if vix_data.get("available_at") else None,
            bool(vix_data.get("availability_verified", True)))
        regime_policy_data = regime_data.get("policy", {})
        reference_configuration = regime_policy_data.get("reference_configuration",
            regime_data.get("reference_configuration", record.get("market_regime_configuration",
                config.get("market_regime_configuration", "exact_index"))))
        if reference_configuration == "sip_proxy_research" and data_configuration.feed.lower() != "sip":
            raise ValueError("sip_proxy_research backtests require dataset.feed=sip; proxy substitution is never implicit")
        regime_policy = MarketRegimePolicy(
            slope_50_lookback_sessions=int(regime_policy_data.get("slope_50_lookback_sessions", 10)),
            slope_200_lookback_sessions=int(regime_policy_data.get("slope_200_lookback_sessions", 20)),
            favorable_risk_pct=_dec(regime_policy_data.get("favorable_risk_pct", "0.50")),
            cautious_risk_pct=_dec(regime_policy_data.get("cautious_risk_pct", "0.25")),
            unfavorable_risk_pct=_dec(regime_policy_data.get("unfavorable_risk_pct", "0")),
            reference_configuration=reference_configuration)
        regime = MarketRegimeEngine(regime_policy).assess(close_at, indices, breadth, vix)
        earnings = tuple(EarningsRecord(item["symbol"], date.fromisoformat(item["session_date"]),
            item["timing"], item["source"], item["source_id"], bool(item["reliable"]),
            int(item.get("revision", 0))) for item in record.get("earnings", ()))
        watchlist = tuple(record["watchlist"])
        pipeline = StockAnalysisPipeline(_StaticUniverse(assets, close_at), candles, scans,
            fundamental_screening=fundamentals, now_provider=lambda close=close_at: close)
        strategies = tuple(EntryStrategy(value) for value in record.get("strategies", ["BREAKOUT"]))
        workflow = CandidateTradeWorkflow(scans, decisions, construction)
        session_services[session] = BacktestSessionServices(pipeline, workflow, watchlist,
            classifications, identifiers, regime, earnings, strategies)

    run = HistoricalBacktester(policy).run_integrated(bars, start=start, end=end,
        session_services=session_services, candle_repository=candles,
        data_configuration=data_configuration, portfolio_policy=portfolio_policy,
        risk_state_store=SQLitePortfolioRiskState(risk_state_path),
        dataset_point_in_time_verified=policy.strict_pit)
    SQLiteBacktestRepository(database_path).persist(run)
    return run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a local SwingTrader historical research simulation")
    parser.add_argument("dataset", help="JSON array of supplied split-adjusted OHLCV daily candles")
    parser.add_argument("--start", required=True, type=date.fromisoformat)
    parser.add_argument("--end", required=True, type=date.fromisoformat)
    parser.add_argument("--equity", default="10000")
    parser.add_argument("--output", help="JSON summary output path")
    parser.add_argument("--proposals", help="JSON array of precomputed hypothetical Proposal records")
    parser.add_argument("--session-inputs", help="JSON as-of universe, regime, identity, and earnings records; runs scanner/workflow services")
    parser.add_argument("--database", help="Local SQLite database for integrated scans, decisions, and immutable run records")
    parser.add_argument("--risk-state-database", help="Persistent portfolio latch database; use a distinct path for each independent research run")
    parser.add_argument("--strict-pit", action="store_true", help="Require caller-supplied verified PIT certification")
    parser.add_argument("--dataset-manifest", help="Validate candle hash, range, adjustment, and strict-mode suitability against a preparation manifest")
    args = parser.parse_args(argv)
    if args.start > args.end:
        parser.error("--start must be on or before --end")
    if args.proposals and args.session_inputs:
        parser.error("--proposals and --session-inputs are mutually exclusive")
    if args.session_inputs and not args.database:
        parser.error("--database is required with --session-inputs")
    if args.session_inputs and not args.risk_state_database:
        parser.error("--risk-state-database is required with --session-inputs")
    if args.strict_pit and not args.session_inputs:
        parser.error("--strict-pit requires --session-inputs and timestamped as-of inputs")
    with open(args.dataset, encoding="utf-8") as source:
        rows = json.load(source)
    if args.dataset_manifest:
        with open(args.dataset_manifest, encoding="utf-8") as source:
            manifest = json.load(source)
        candle_hash = hashlib.sha256(Path(args.dataset).read_bytes()).hexdigest()
        expected_hash = manifest.get("content_hashes", {}).get("candles.json")
        if expected_hash != candle_hash:
            parser.error("dataset candle file does not match the preparation manifest hash")
        if manifest.get("adjustment") != "split":
            parser.error("dataset manifest does not certify split-adjusted candles")
        if date.fromisoformat(manifest["requested_start"]) > args.start or date.fromisoformat(manifest["requested_end"]) < args.end:
            parser.error("requested backtest range is outside the dataset manifest's requested simulation range")
        if date.fromisoformat(manifest["candle_start"]) > args.start or date.fromisoformat(manifest["candle_end"]) < args.end:
            parser.error("requested backtest range is outside the prepared candle range")
        if args.strict_pit and not manifest.get("strict_mode_suitable", False):
            parser.error("dataset manifest marks this dataset unsuitable for strict point-in-time backtesting")
        policy_id = manifest.get("dataset_id")
    else:
        policy_id = args.dataset
    bars = tuple(DailyBar(row["symbol"], _dt(row["timestamp"]), float(row["open"]),
        float(row["high"]), float(row["low"]), float(row["close"]), float(row["volume"]),
        float(row["vwap"]) if row.get("vwap") is not None else None,
        int(row["trade_count"]) if row.get("trade_count") is not None else None) for row in rows)
    policy = BacktestPolicy(initial_equity=Decimal(args.equity), dataset_id=policy_id,
        strict_pit=args.strict_pit)
    if args.session_inputs:
        run = _run_integrated(bars, args.session_inputs, args.database, args.risk_state_database,
            args.start, args.end, policy)
    else:
        run = HistoricalBacktester(policy).run(bars, _load_proposals(args.proposals) if args.proposals else (),
            start=args.start, end=args.end)
        if args.database:
            SQLiteBacktestRepository(args.database).persist(run)
    payload = json.dumps({"run_id": run.run_id, "input_hash": run.input_hash,
        "metrics": asdict(run.metrics), "scans": [asdict(item) for item in run.scans],
        "trades": [asdict(item) for item in run.trades],
        "rejected": run.rejected, "risk_events": run.risk_events,
        "data_quality": run.data_quality}, indent=2, default=str)
    if args.output:
        Path(args.output).write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
