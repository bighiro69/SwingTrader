from datetime import date, datetime, timedelta, timezone
import json

import pytest

from swing_trader.config import Settings
from swing_trader.data.historical_bars import (DailyBar, HistoricalBarsResult,
    HistoricalDataConfiguration, RetrievalStatus, SymbolBarsResult)
from swing_trader.data.sec_reference import (CurrentCompanyProfile, CurrentTickerMapBatch,
    CurrentTickerMapping)
from swing_trader.research.daily import (DailyResearchError, DailyResearchRunner,
    DailyRunRepository, session_readiness)
from swing_trader.storage.sqlite import (DatasetConfigurationError, SQLiteDatabase,
    SQLiteHistoricalCandleRepository)
from swing_trader.universe.models import AlpacaAssetRecord, UniverseAssetBatch

UTC = timezone.utc


def settings():
    return Settings(alpaca_api_key="", alpaca_api_secret="", sec_user_agent="",
        finnhub_api_key="", database_url="sqlite:///ignored.db")


class _SIPMarketClient:
    def __init__(self, retrieved_at=datetime(2025, 1, 10, 21, 15, tzinfo=UTC)):
        self.retrieved_at = retrieved_at
        self.calls = []

    def get_daily_bars(self, symbols, start, end):
        self.calls.append((tuple(symbols), start, end))
        bars = {symbol: SymbolBarsResult(symbol, RetrievalStatus.SUCCESS, bars=(DailyBar(
            symbol, datetime(2025, 1, 10, 21, tzinfo=UTC), 100, 102, 99, 101, 1_000_000),),
            completeness_established=True) for symbol in symbols}
        return HistoricalBarsResult(RetrievalStatus.SUCCESS, bars,
            configuration=HistoricalDataConfiguration(feed="sip", availability_delay_seconds=900),
            request_end_at=datetime(2025, 1, 10, 21, tzinfo=UTC),
            retrieved_at=self.retrieved_at)


class _TimestampedAssets:
    def __init__(self, retrieved_at):
        self.retrieved_at = retrieved_at

    def get_assets(self):
        return UniverseAssetBatch((AlpacaAssetRecord("AAPL", "Apple", "NASDAQ",
            "us_equity", "active", True, self.retrieved_at),), self.retrieved_at, True)


class _TimestampedSECReference:
    def __init__(self, retrieved_at):
        self.retrieved_at = retrieved_at

    def get_current_ticker_map(self, *, symbols):
        mapping = CurrentTickerMapping("AAPL", "0000320193", "Apple Inc", "NASDAQ",
            "sec_edgar", "sec-map:aapl", self.retrieved_at)
        return CurrentTickerMapBatch((mapping,), self.retrieved_at, "hash", True)

    def get_current_company_profile(self, cik):
        return CurrentCompanyProfile(cik, "Apple Inc", ("AAPL",), ("NASDAQ",),
            "3571", "Electronic Computers", "sec_edgar", "sec-profile:" + cik,
            self.retrieved_at)


def test_session_readiness_observes_xnys_close_and_holiday():
    before_close = session_readiness(datetime(2025, 1, 10, 20, 59, tzinfo=UTC))
    after_close = session_readiness(datetime(2025, 1, 10, 21, 1, tzinfo=UTC))
    mlk_day = session_readiness(datetime(2025, 1, 20, 22, tzinfo=UTC))
    assert not before_close.ready and before_close.session_date == date(2025, 1, 10)
    assert after_close.ready and after_close.session_date == date(2025, 1, 10)
    assert not mlk_day.ready and mlk_day.next_session == date(2025, 1, 21)


def test_session_readiness_applies_sip_delay_after_early_close():
    # Friday after Thanksgiving closes at 13:00 ET (18:00 UTC).
    delay = timedelta(minutes=15)
    assert not session_readiness(datetime(2025, 11, 28, 18, 14, 59, tzinfo=UTC),
        delay=delay).ready
    result = session_readiness(datetime(2025, 11, 28, 18, 15, tzinfo=UTC), delay=delay)
    assert result.ready and result.session_close == datetime(2025, 11, 28, 18, 15, tzinfo=UTC)


def test_daily_run_claim_blocks_duplicates_and_requires_explicit_recovery(tmp_path):
    repository = DailyRunRepository(SQLiteDatabase(f"sqlite:///{tmp_path / 'runs.db'}"))
    start = datetime(2025, 1, 10, 22, tzinfo=UTC)
    assert repository.claim(date(2025, 1, 10), start) == "daily-2025-01-10"
    with pytest.raises(DailyResearchError, match="already in progress"):
        repository.claim(date(2025, 1, 10), start + timedelta(minutes=5))
    with pytest.raises(DailyResearchError, match="--recover"):
        repository.claim(date(2025, 1, 10), start + timedelta(hours=3))
    assert repository.claim(date(2025, 1, 10), start + timedelta(hours=3), recover=True) == "daily-2025-01-10"


def test_daily_research_runs_actual_pipeline_and_persists_fail_closed_proposal(tmp_path):
    now = datetime(2025, 1, 10, 22, tzinfo=UTC)
    database_path = tmp_path / "daily.sqlite"
    runner = DailyResearchRunner(database_path, symbols=["AAPL"], settings=settings(), now_provider=lambda: now)
    result = runner.run()
    assert result.session_date == date(2025, 1, 10)
    assert result.candidates == 1 and result.qualified == 0
    assert result.proposals == 1 and result.actionable_proposals == 0
    assert "IEX" in result.volume_coverage
    with pytest.raises(DailyResearchError, match="already completed"):
        runner.run()
    with SQLiteDatabase(f"sqlite:///{database_path}").connection() as connection:
        proposal = connection.execute("SELECT payload FROM trade_decisions WHERE kind='proposal'").fetchone()
        row = connection.execute("SELECT status, payload FROM daily_research_runs").fetchone()
    assert row["status"] == "COMPLETE"
    proposal_doc = json.loads(proposal["payload"])
    assert proposal_doc["proposal"]["actionable"] is False
    assert "portfolio_risk" in {name for name, _, _ in proposal_doc["proposal"]["gates"]}
    assert result.scan_id


def test_daily_runner_refuses_before_session_close(tmp_path):
    runner = DailyResearchRunner(tmp_path / "daily.sqlite", symbols=["AAPL"], settings=settings(),
        now_provider=lambda: datetime(2025, 1, 10, 20, 0, tzinfo=UTC))
    with pytest.raises(DailyResearchError, match="has not elapsed"):
        runner.run()


def test_sip_daily_runner_waits_for_close_plus_configured_delay(tmp_path):
    configured = Settings(alpaca_data_feed="sip", alpaca_sip_delay_minutes=30,
        alpaca_api_key="", alpaca_api_secret="", sec_user_agent="", finnhub_api_key="")
    runner = DailyResearchRunner(tmp_path / "daily-sip.sqlite", symbols=["AAPL"],
        settings=configured, now_provider=lambda: datetime(2025, 1, 10, 21, 29, 59, tzinfo=UTC))
    with pytest.raises(DailyResearchError, match="has not elapsed"):
        runner.run()


def test_complete_daily_sip_workflow_uses_one_feed_for_database_provider_and_persistence(tmp_path):
    now = datetime(2025, 1, 10, 22, tzinfo=UTC)
    client = _SIPMarketClient()
    configured = Settings(alpaca_data_feed="iex", alpaca_sip_delay_minutes=15,
        alpaca_api_key="", alpaca_api_secret="", sec_user_agent="", finnhub_api_key="")
    database_path = tmp_path / "daily-sip.sqlite"
    progress = []
    runner = DailyResearchRunner(database_path, symbols=["AAPL"], settings=configured,
        feed="sip", market_client=client, now_provider=lambda: now, progress_callback=progress.append)

    result = runner.run()

    assert result.feed == "sip"
    assert client.calls and "AAPL" in client.calls[0][0] and "SPY" in client.calls[0][0]
    metadata = runner.candles.get_dataset_metadata()
    assert metadata and metadata.feed == "sip"
    assert all(record.source_retrieved_at == datetime(2025, 1, 10, 21, 15, tzinfo=UTC)
        for symbol in ("AAPL", "SPY") for record in runner.candles.get_coverage_records(symbol))
    assert any(event["phase"] == "scan" and event["status"] == "complete" for event in progress)
    assert all({"processed", "provider", "elapsed_seconds", "status"} <= set(event) for event in progress)


def test_daily_scan_asof_advances_to_asset_identity_and_market_data_availability(tmp_path):
    observed_times = iter((
        datetime(2025, 1, 10, 21, 20, tzinfo=UTC),  # readiness / run claim
        datetime(2025, 1, 10, 21, 24, tzinfo=UTC),  # after SEC collection
        datetime(2025, 1, 10, 21, 27, tzinfo=UTC),  # run completion
    ))
    last_now = datetime(2025, 1, 10, 21, 27, tzinfo=UTC)
    def test_clock():
        nonlocal last_now
        try:
            last_now = next(observed_times)
        except StopIteration:
            pass
        return last_now
    sec_available = datetime(2025, 1, 10, 21, 22, tzinfo=UTC)
    assets_available = datetime(2025, 1, 10, 21, 25, tzinfo=UTC)
    candles_available = datetime(2025, 1, 10, 21, 26, tzinfo=UTC)
    configured = Settings(alpaca_data_feed="sip", alpaca_sip_delay_minutes=15,
        alpaca_api_key="", alpaca_api_secret="", sec_user_agent="", finnhub_api_key="")
    runner = DailyResearchRunner(tmp_path / "daily-availability.sqlite", symbols=["AAPL"],
        settings=configured, now_provider=test_clock,
        asset_provider=_TimestampedAssets(assets_available),
        sec_reference=_TimestampedSECReference(sec_available),
        market_client=_SIPMarketClient(candles_available))

    result = runner.run()

    assert result.session_date == date(2025, 1, 10)
    assert result.decision_available_at == candles_available
    persisted = runner.scans.get_scan(result.scan_id)
    assert persisted is not None and persisted.as_of == candles_available
    candidate = next(item for item in json.loads(persisted.result_payload)["candidates"]
        if item["symbol"] == "AAPL")
    assert candidate["asset"]["symbol"] == "AAPL"
    assert candidate["company_identifier"]["available_at"] == sec_available.isoformat()
    with pytest.raises(DailyResearchError, match="already completed"):
        runner.run()
    assert runner.scans.get_scan(result.scan_id).as_of == candles_available


def test_daily_sip_runner_preserves_and_rejects_existing_iex_metadata(tmp_path):
    database_path = tmp_path / "existing-iex.sqlite"
    database = SQLiteDatabase(f"sqlite:///{database_path}")
    iex = SQLiteHistoricalCandleRepository(database,
        HistoricalDataConfiguration(feed="iex", availability_delay_seconds=0))
    original = iex.get_dataset_metadata()
    configured = Settings(alpaca_data_feed="iex", alpaca_sip_delay_minutes=15,
        alpaca_api_key="", alpaca_api_secret="", sec_user_agent="", finnhub_api_key="")

    with pytest.raises(DatasetConfigurationError, match="Existing metadata was preserved"):
        DailyResearchRunner(database_path, symbols=["AAPL"], settings=configured, feed="sip")

    assert SQLiteHistoricalCandleRepository(database,
        HistoricalDataConfiguration(feed="iex", availability_delay_seconds=0)).get_dataset_metadata() == original


def test_daily_proxy_research_uses_sip_spy_qqq_and_keeps_vix_breadth_indeterminate(tmp_path):
    import exchange_calendars as xcals
    class ProxyMarket:
        def get_daily_bars(self, symbols, start, end):
            sessions = xcals.get_calendar("XNYS").sessions_in_range(start.isoformat(), end.isoformat())
            output = {}
            for symbol in symbols:
                values = tuple(DailyBar(symbol, xcals.get_calendar("XNYS").session_close(label).to_pydatetime(),
                    100 + index / 10, 102 + index / 10, 99 + index / 10, 101 + index / 10, 2_000_000)
                    for index, label in enumerate(sessions))
                output[symbol] = SymbolBarsResult(symbol, RetrievalStatus.SUCCESS, values,
                    completeness_established=True)
            return HistoricalBarsResult(RetrievalStatus.SUCCESS, output,
                configuration=HistoricalDataConfiguration(feed="sip", availability_delay_seconds=900),
                request_end_at=datetime(2025, 1, 10, 21, tzinfo=UTC),
                retrieved_at=datetime(2025, 1, 10, 21, 20, tzinfo=UTC))

    configured = Settings(alpaca_data_feed="sip", alpaca_sip_delay_minutes=15,
        alpaca_api_key="", alpaca_api_secret="", sec_user_agent="", finnhub_api_key="")
    runner = DailyResearchRunner(tmp_path / "proxy-daily.sqlite", symbols=["AAPL"], settings=configured,
        market_client=ProxyMarket(), market_regime_configuration="sip_proxy_research",
        sector_reference_symbols=("XLK",), now_provider=lambda: datetime(2025, 1, 10, 22, tzinfo=UTC))
    result = runner.run()
    assert result.market_regime_configuration == "sip_proxy_research"
    assert result.market_references["scoring_points"] == 0
    with runner.database.connection() as connection:
        stored = connection.execute("SELECT payload FROM market_regime_assessments ORDER BY as_of DESC LIMIT 1").fetchone()
    regime = json.loads(stored["payload"])
    assert regime["reference_configuration"] == "sip_proxy_research"
    assert regime["research_only"] is True
    assert regime["index_assessments"][0]["symbol"] == "SPX (proxy: SPY)"
    assert regime["breadth_status"] == "MISSING" and regime["vix_status"] == "MISSING"


def test_finnhub_calendar_retrieval_time_advances_prospective_scan_asof(tmp_path):
    from swing_trader.data.finnhub_calendar import EarningsCalendarBatch
    available_at = datetime(2025, 1, 10, 22, 30, tzinfo=UTC)
    class Calendar:
        def get_calendar(self, start, end):
            return EarningsCalendarBatch((), start, end, available_at, "hash", "finnhub",
                "CURRENT_FORWARD_SNAPSHOT", True)
    configured = Settings(alpaca_api_key="", alpaca_api_secret="", sec_user_agent="", finnhub_api_key="")
    runner = DailyResearchRunner(tmp_path / "earnings-asof.sqlite", symbols=["AAPL"], settings=configured,
        finnhub_calendar=Calendar(), now_provider=lambda: datetime(2025, 1, 10, 22, tzinfo=UTC))
    result = runner.run()
    assert result.decision_available_at == available_at
    stored = runner.scans.get_scan(result.scan_id)
    assert stored is not None and stored.as_of == available_at

