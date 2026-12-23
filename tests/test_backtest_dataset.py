from datetime import date, datetime, timezone

import exchange_calendars as xcals
import pytest

from swing_trader.backtest.dataset import HistoricalDatasetPreparer
from swing_trader.backtest.cli import main as backtest_main
from swing_trader.config import Settings
from swing_trader.data.historical_bars import (
    DailyBar, HistoricalBarsResult, HistoricalDataConfiguration,
    RetrievalStatus, SymbolBarsResult,
)
from swing_trader.storage import SQLiteDatabase, SQLiteFundamentalRepository, SQLiteHistoricalCandleRepository

UTC = timezone.utc


class _Market:
    feed = type("Feed", (), {"value": "iex"})()

    def __init__(self):
        self.calls = 0

    def get_daily_bars(self, symbols, start, end):
        self.calls += 1
        calendar = xcals.get_calendar("XNYS")
        sessions = calendar.sessions_in_range(start.isoformat(), end.isoformat())
        found = {}
        for symbol in symbols:
            found[symbol] = tuple(DailyBar(symbol,
                calendar.session_close(day).to_pydatetime(), 100, 102, 99, 101, 100000)
                for day in sessions)
        return HistoricalBarsResult(RetrievalStatus.SUCCESS,
            {symbol: SymbolBarsResult(symbol, RetrievalStatus.SUCCESS, bars=bars,
                completeness_established=True) for symbol, bars in found.items()},
            configuration=HistoricalDataConfiguration(feed="iex"))


def test_preparation_caches_complete_candles_and_reports_missing_gates(tmp_path):
    database = SQLiteDatabase(f"sqlite:///{tmp_path / 'prepared.sqlite'}")
    candles = SQLiteHistoricalCandleRepository(database)
    fundamentals = SQLiteFundamentalRepository(database)
    market = _Market()
    prep = HistoricalDatasetPreparer(candles, fundamentals, market_client=market)
    arguments = dict(symbols=("XYZ",), cik_by_symbol={}, start=date(2024, 1, 8),
        end=date(2024, 1, 12), output_dir=tmp_path / "dataset", include_current_asset_snapshot=False)

    manifest = prep.prepare(**arguments)
    second = prep.prepare(**arguments)

    assert market.calls == 1
    assert manifest.coverage["XYZ"]["warmup_sessions_present"] >= 200
    assert manifest.coverage["SPY"]["target_sessions_missing"] == []
    assert "historical_universe_membership:INDETERMINATE" in manifest.gate_blockers["XYZ"]
    assert "security_classification:INDETERMINATE" in manifest.gate_blockers["XYZ"]
    assert not manifest.strict_mode_suitable
    assert not manifest.research_mode_suitable
    assert second.checks[0].status == "CACHED"
    assert manifest.content_hashes["candles.json"]


def test_sidecar_rejects_etf_proxies_for_spx_ndx(tmp_path):
    sidecar = tmp_path / "sidecar.json"
    sidecar.write_text('{"sessions":[{"date":"2024-01-08","watchlist":["XYZ"],'
        '"market_regime":{"indices":[{"symbol":"SPY"},{"symbol":"QQQ"}],'
        '"breadth":{"observed_at":"2024-01-08T21:00:00+00:00"},'
        '"vix":{"observed_at":"2024-01-08T21:00:00+00:00"}}}]}', encoding="utf-8")

    with pytest.raises(ValueError, match="exact SPX and NDX"):
        HistoricalDatasetPreparer._validate_sidecar(sidecar, date(2024, 1, 8),
            date(2024, 1, 8), ("XYZ",))


def test_proxy_sidecar_requires_explicit_configuration_label(tmp_path):
    sidecar = tmp_path / "proxy-config.json"
    sidecar.write_text('{"sessions":[{"date":"2024-01-08","watchlist":["XYZ"],'
        '"market_regime":{"indices":[{"symbol":"SPY"},{"symbol":"QQQ"}]}}]}', encoding="utf-8")
    with pytest.raises(ValueError, match="must explicitly declare reference_configuration"):
        HistoricalDatasetPreparer._validate_sidecar(sidecar, date(2024, 1, 8),
            date(2024, 1, 8), ("XYZ",), market_regime_configuration="sip_proxy_research")
def test_prepared_manifest_is_consumed_by_backtest_cli(tmp_path, capsys):
    database = SQLiteDatabase(f"sqlite:///{tmp_path / 'cli-cache.sqlite'}")
    candles = SQLiteHistoricalCandleRepository(database)
    prep = HistoricalDatasetPreparer(candles, SQLiteFundamentalRepository(database),
        market_client=_Market())
    output = tmp_path / "dataset"
    prep.prepare(symbols=("XYZ",), cik_by_symbol={}, start=date(2024, 1, 8),
        end=date(2024, 1, 12), output_dir=output, include_current_asset_snapshot=False)

    status = backtest_main([str(output / "candles.json"), "--dataset-manifest",
        str(output / "manifest.json"), "--start", "2024-01-08", "--end", "2024-01-12"])

    assert status == 0
    assert '"benchmark_return_pct"' in capsys.readouterr().out


def test_proxy_dataset_preparation_is_explicit_sip_and_adds_qqq_reference(tmp_path):
    from swing_trader.data.historical_bars import HistoricalDataConfiguration
    database = SQLiteDatabase(f"sqlite:///{tmp_path / 'proxy.sqlite'}")
    candles = SQLiteHistoricalCandleRepository(database, HistoricalDataConfiguration(feed="sip"))
    prep = HistoricalDatasetPreparer(candles, SQLiteFundamentalRepository(database),
        settings=Settings(alpaca_data_feed="sip", alpaca_api_key="", alpaca_api_secret="",
            sec_user_agent="", finnhub_api_key=""), market_regime_configuration="sip_proxy_research")
    manifest = prep.prepare(symbols=("XYZ",), cik_by_symbol={}, start=date(2024, 1, 8),
        end=date(2024, 1, 12), output_dir=tmp_path / "proxy-dataset")
    assert manifest.feed == "sip"
    assert manifest.market_regime_configuration == "sip_proxy_research"
    assert "QQQ" in manifest.coverage and "QQQ" in manifest.reference_symbols
    assert "market_regime_spy_qqq_proxy_breadth_vix" in manifest.missing_inputs
