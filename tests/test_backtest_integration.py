from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json

import exchange_calendars as xcals

from swing_trader.analysis import (
    BreadthObservation, CompanyIdentifier, IndexMarketCondition, MarketRegimeEngine, MarketRegimePolicy,
    VIXObservation,
)
from swing_trader.analysis.pipeline import StockAnalysisPipeline
from swing_trader.backtest import (
    BacktestPolicy, BacktestSessionServices, HistoricalBacktester, SQLiteBacktestRepository,
)
from swing_trader.data.historical_bars import DailyBar, HistoricalDataConfiguration
from swing_trader.fundamentals.models import (
    EPSBasis, EarningsSurpriseObservation, FundamentalObservation, FundamentalQuality,
)
from swing_trader.risk import (
    CandidateTradeWorkflow, ConstructionPolicy, EarningsRecord, PortfolioPolicy,
    SQLiteTradeDecisionRepository,
)
from swing_trader.screening.service import FundamentalScreeningService
from swing_trader.storage import (
    SQLiteAnalysisScanRepository, SQLiteDatabase, SQLiteHistoricalCandleRepository,
)
from swing_trader.universe import (
    AlpacaAssetRecord, MarketCapCategory, SecurityClassification, UniverseAssetBatch,
)

UTC = timezone.utc
class FixtureAssets:
    def __init__(self, symbols, available_at):
        self.symbols, self.available_at = symbols, available_at

    def get_assets(self):
        return UniverseAssetBatch(tuple(AlpacaAssetRecord(symbol, symbol, "NASDAQ", "us_equity",
            "active", True, self.available_at) for symbol in self.symbols), self.available_at, True)


class FixtureFundamentalRepository:
    """Synthetic source observations are evaluated by the real fundamental engine."""
    def __init__(self):
        self.observations = {}
        self.surprises = {}
        for index, symbol in enumerate(("AAA", "BBB", "CCC", "DDD")):
            cik = f"000000000{index + 1}"
            self.observations[cik] = self._observations(cik)
            self.surprises[symbol] = self._surprises(symbol)

    @staticmethod
    def _observations(cik):
        values = []
        seq = 0
        eps = {(2023,1):"0.70", (2023,2):"0.80", (2023,3):"0.90", (2023,4):"1.00",
               (2024,1):"0.80", (2024,2):"1.00", (2024,3):"1.08", (2024,4):"1.25"}
        revenue = {(2023,1):"100", (2023,2):"210", (2023,3):"330", (2023,4):"460",
                   (2024,1):"120", (2024,2):"250", (2024,3):"390", (2024,4):"560"}
        for (year, quarter), amount in eps.items():
            month = 1 + (quarter - 1) * 3
            period_start = date(year, month, 1)
            end_month = month + 2
            period_end = date(year, 12, 31) if end_month == 12 else date(year, end_month + 1, 1) - timedelta(days=1)
            form = "10-K" if quarter == 4 else "10-Q"
            available = datetime.combine(period_end + timedelta(days=45), datetime.min.time(), UTC) + timedelta(hours=21)
            for metric, tag, value, start, unit, basis in (
                ("eps", "EarningsPerShareDiluted", amount, period_start, "USD / shares", "diluted"),
                ("revenue", "Revenues", revenue[(year, quarter)], date(year, 1, 1), "USD", None),
            ):
                seq += 1
                values.append(FundamentalObservation(cik, f"{cik}-24-{seq:06d}", metric, "us-gaap", tag,
                    Decimal(value), unit, start, period_end, year, f"Q{quarter}", form, period_end,
                    available, available, "accepted_at", available + timedelta(minutes=1), f"fixture-{cik}-{seq}",
                    "us_gaap", basis, FundamentalQuality.VALID))
        for year, annual_eps, income, beginning, ending in ((2023,"4","50","300","400"),(2024,"5","100","400","500")):
            period_end = date(year, 12, 31)
            available = datetime.combine(period_end + timedelta(days=45), datetime.min.time(), UTC) + timedelta(hours=21)
            for metric, tag, value, start, unit, basis in (
                ("eps", "EarningsPerShareDiluted", annual_eps, date(year, 1, 1), "USD / shares", "diluted"),
                ("net_income", "NetIncomeLoss", income, date(year, 1, 1), "USD", None),
                ("stockholders_equity", "StockholdersEquity", beginning, None, "USD", None),
                ("stockholders_equity", "StockholdersEquity", ending, None, "USD", None),
            ):
                seq += 1
                end = date(year - 1, 12, 31) if metric == "stockholders_equity" and value == beginning else period_end
                values.append(FundamentalObservation(cik, f"{cik}-24-{seq:06d}", metric, "us-gaap", tag,
                    Decimal(value), unit, start, end, year, "FY", "10-K", period_end, available, available,
                    "accepted_at", available + timedelta(minutes=1), f"fixture-{cik}-{seq}", "us_gaap", basis,
                    FundamentalQuality.VALID))
        return tuple(values)

    @staticmethod
    def _surprises(symbol):
        records = []
        for year, quarter, period_end, eps in (
            (2024, 1, date(2024,3,31), "0.9"), (2024, 2, date(2024,6,30), "1.1"),
            (2024, 3, date(2024,9,30), "1.2"), (2024, 4, date(2024,12,31), "1.3")):
            available = datetime.combine(period_end + timedelta(days=45), datetime.min.time(), UTC) + timedelta(hours=21)
            records.append(EarningsSurpriseObservation(symbol, period_end, year, quarter, Decimal(eps),
                Decimal("1.0"), EPSBasis.GAAP_DILUTED, available, available, available + timedelta(minutes=1),
                "fixture", "fixture/earnings", f"{symbol}:{period_end}", True, FundamentalQuality.VALID))
        return tuple(records)

    def get_observations(self, cik, as_of, *, metric=None):
        return tuple(item for item in self.observations.get(cik, ())
            if item.available_at <= as_of and (metric is None or item.metric == metric))

    def get_earnings_surprises(self, symbol, as_of, *, limit=4):
        return tuple(item for item in self.surprises.get(symbol.upper(), ())
            if item.retrieved_at <= as_of and item.publicly_available_at <= as_of)[:limit]

    def persist_screen_result(self, result):
        return None


def _market_regime(at):
    indices = tuple(IndexMarketCondition(symbol, Decimal("110"), Decimal("105"), Decimal("100"),
        Decimal("1"), Decimal("1"), at, "fixture", f"{symbol}:{at.date()}") for symbol in ("SPX", "NDX"))
    return MarketRegimeEngine(MarketRegimePolicy()).assess(at, indices,
        BreadthObservation(Decimal("70"), at, "fixture", f"breadth:{at.date()}"),
        VIXObservation(Decimal("15"), at, "fixture", f"vix:{at.date()}"))


def _synthetic_bars(history_sessions, sim_sessions):
    symbols = ("AAA", "BBB", "CCC", "DDD")
    all_sessions = (*history_sessions, *sim_sessions)
    calendar = xcals.get_calendar("XNYS")
    result = []
    trend_length = len(history_sessions) - 60
    starts = {"AAA": 25.0, "BBB": 30.0, "CCC": 35.0, "DDD": 40.0}
    for symbol in symbols:
        for index, session in enumerate(all_sessions):
            if index < trend_length:
                close = starts[symbol] + (105.5 - starts[symbol]) * index / (trend_length - 1)
                high, low, volume = close * 1.006, close * 0.994, 350_000
            else:
                base_index = index - trend_length
                close, high, low, volume = 105.5, 106.0, 104.5, 500_000
                if base_index == 6:
                    high = 110.0
                elif base_index == 22:
                    high = 108.0
                elif base_index == 38:
                    high = 107.0
                if base_index == 14:
                    low = 100.0
                elif base_index == 30:
                    low = 103.0
                elif base_index == 46:
                    low = 103.7
                if base_index >= 50:
                    volume = 250_000
            if session == sim_sessions[0]:
                high, low, close, volume = 106.8, 104.7, 106.5, 1_000_000
            elif session == sim_sessions[1]:
                high, low, close, volume = 111.0, 105.0, 110.0, 500_000
            elif session == sim_sessions[2]:
                high, low, close, volume = 115.0, 110.0, 114.0, 500_000
            elif session == sim_sessions[3]:
                high, low, close, volume = 117.0, 112.0, 116.0, 500_000
            elif session == sim_sessions[4]:
                high, low, close, volume = 117.0, 105.0, 108.0, 500_000
            at = calendar.session_close(session.isoformat()).to_pydatetime()
            result.append(DailyBar(symbol, at, close, high, low, close, volume))
    for index, session in enumerate(all_sessions):
        close = 80 + index * 0.07
        at = calendar.session_close(session.isoformat()).to_pydatetime()
        result.append(DailyBar("SPY", at, close, close + 0.5, close - 0.5, close, 2_000_000))
    return tuple(result)


def test_real_scan_to_proposal_to_execution_benchmark_and_immutable_records(tmp_path):
    calendar = xcals.get_calendar("XNYS")
    labels = calendar.sessions_in_range("2023-01-03", "2025-02-28")
    all_dates = tuple(label.date() for label in labels)
    sim_sessions = all_dates[-5:]
    history_sessions = all_dates[-335:-5]
    bars = _synthetic_bars(history_sessions, sim_sessions)

    database = SQLiteDatabase(f"sqlite:///{tmp_path / 'integrated.sqlite'}")
    config = HistoricalDataConfiguration(provider="fixture", feed="sip", adjustment="split",
        availability_delay_seconds=900)
    candles = SQLiteHistoricalCandleRepository(database, config)
    scans = SQLiteAnalysisScanRepository(database)
    decisions = SQLiteTradeDecisionRepository(database)
    identifiers = {symbol: CompanyIdentifier(
        symbol, f"000000000{index + 1}", "fixture", f"issuer:{symbol}",
        datetime(2022, 1, 1, tzinfo=UTC)) for index, symbol in enumerate(("AAA", "BBB", "CCC", "DDD"))}
    industries = {"AAA": "Growth One", "BBB": "Growth One", "CCC": "Growth Two", "DDD": "Growth Two"}
    sessions = {}
    for session in sim_sessions:
        close_at = calendar.session_close(session.isoformat()).to_pydatetime()
        classifications = {symbol: SecurityClassification(symbol, True, False, False, False,
            industries[symbol], MarketCapCategory.MID, market_cap=Decimal("1000000000"),
            provider="fixture", source_id=f"class:{symbol}",
            available_at=datetime(2022, 1, 1, tzinfo=UTC)) for symbol in industries}
        fundamentals = FundamentalScreeningService(FixtureFundamentalRepository())
        pipeline = StockAnalysisPipeline(FixtureAssets(tuple(industries), close_at), candles, scans,
            fundamental_screening=fundamentals, now_provider=lambda close=close_at: close)
        workflow = CandidateTradeWorkflow(scans, decisions, ConstructionPolicy(
            minimum_portfolio_risk_policy_configured=True))
        earnings = tuple(EarningsRecord(symbol, date(2026, 1, 30), "BMO", "fixture", f"earn:{symbol}", True)
            for symbol in industries)
        sessions[session] = BacktestSessionServices(pipeline, workflow, tuple(industries),
            classifications, identifiers, _market_regime(close_at), earnings)

    policy = PortfolioPolicy(max_aggregate_risk_pct=Decimal("3"),
        max_capital_exposure_pct=Decimal("80"), max_single_position_capital_pct=Decimal("20"))
    simulator = HistoricalBacktester(BacktestPolicy(max_participation=Decimal("0.1"),
        slippage_bps=Decimal("0"), commission_per_share=Decimal("0.01")))
    result = simulator.run_integrated(bars, start=sim_sessions[0], end=sim_sessions[-1],
        session_services=sessions, candle_repository=candles, data_configuration=config,
        portfolio_policy=policy)
    assert result.scans and all(scan.scan_id for scan in result.scans)
    assert result.scans[0].qualified_count >= 1, result.scans[0]
    scan_payload = json.loads(scans.get_scan(result.scans[0].scan_id).result_payload)
    qualified = next(item for item in scan_payload["candidates"] if item["symbol"] == "AAA")
    assert qualified["status"] == "QUALIFIED"
    assert all(item["status"] == "PASS" for item in qualified["fundamental_criteria"])
    assert result.scans[0].actionable_count >= 1, result.scans[0].rejections
    assert result.orders and result.fills
    assert result.fills[0].session > result.scans[0].session
    first_close = calendar.session_close(sim_sessions[0].isoformat()).to_pydatetime()
    first_decision = next(item.proposal.decision_at for item in result.proposals
        if item.proposal.decision_at.astimezone(UTC).date() == first_close.date())
    assert first_decision == first_close + timedelta(minutes=15)
    assert result.benchmark_curve and result.metrics.benchmark_return_pct is not None
    assert result.metrics.total_costs > 0
    assert result.metrics.ending_equity != result.metrics.starting_equity
    assert result.metrics.completed_trades >= 1, result.trades
    assert result.attribution and result.metrics.expectancy_r is not None
    assert result.metrics.starting_equity == Decimal("10000")
    assert abs(result.metrics.ending_equity - Decimal("10088.88142857142856875")) < Decimal("0.0000000001")
    assert result.metrics.total_return_pct == (result.metrics.ending_equity / Decimal("10000") - 1) * 100
    assert abs(result.metrics.benchmark_return_pct - Decimal("0.2715809893307468477")) < Decimal("0.0000000001")
    assert result.metrics.total_costs == Decimal("0.34")
    assert result.trades[0].realized_r is not None and result.trades[0].realized_r > Decimal("1.8")
    assert result.trades[0].rs_percentile is not None
    assert result.metrics.annualized_return_pct is None and result.metrics.trades_per_year is None

    store = SQLiteBacktestRepository(str(tmp_path / "runs.sqlite"))
    store.persist(result)
    store.persist(result)
    assert store.get(result.run_id)["input_hash"] == result.input_hash
    assert store.records(result.run_id, "fills")
