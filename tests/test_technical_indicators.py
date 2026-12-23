from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from exchange_calendars import get_calendar

from swing_trader.data.historical_bars import (
    DailyBar,
    HistoricalDataConfiguration,
    HistoricalBarsResult,
    RetrievalStatus,
    SymbolBarsResult,
    completed_trading_sessions,
)
from swing_trader.indicators import (
    IndicatorConfigurationError,
    TechnicalIndicatorEngine,
)
from swing_trader.storage import (
    DatasetMetadata,
    SQLiteDatabase,
    SQLiteHistoricalCandleRepository,
)

UTC = timezone.utc
TEST_NOW = datetime(2025, 1, 6, 22, tzinfo=UTC)
DATASET_CONFIGURATION = HistoricalDataConfiguration(
    provider="alpaca",
    feed="iex",
    adjustment="split",
)


def create_repository(tmp_path: Path) -> SQLiteHistoricalCandleRepository:
    path = tmp_path / "indicators.sqlite"
    return SQLiteHistoricalCandleRepository(
        SQLiteDatabase(f"sqlite:///{path}"),
        dataset_configuration=DATASET_CONFIGURATION,
    )


def trading_sessions(end: date, count: int, now: datetime = TEST_NOW) -> list[date]:
    start = end - timedelta(days=600)
    all_sessions = sorted(completed_trading_sessions(start, end, now=now))
    return all_sessions[-count:]


def make_bar(
    symbol: str,
    session: date,
    close: float,
    *,
    volume: float = 100.0,
    high: float | None = None,
    low: float | None = None,
) -> DailyBar:
    return DailyBar(
        symbol=symbol,
        timestamp=datetime.combine(session, datetime.min.time(), tzinfo=UTC),
        open=close,
        high=close + 2 if high is None else high,
        low=close - 1 if low is None else low,
        close=close,
        volume=volume,
    )


def insert_series(
    repository: SQLiteHistoricalCandleRepository,
    symbol: str,
    sessions: list[date],
    close_for_index,
    *,
    volume: float = 100.0,
    omitted: set[date] | None = None,
    reverse: bool = False,
) -> None:
    omitted = omitted or set()
    bars = [
        make_bar(symbol, session, close_for_index(index), volume=volume)
        for index, session in enumerate(sessions)
        if session not in omitted
    ]
    repository.upsert_many(
        list(reversed(bars)) if reverse else bars,
        configuration=DATASET_CONFIGURATION,
    )


def test_all_moving_averages_use_full_chronological_sessions(tmp_path) -> None:
    repository = create_repository(tmp_path)
    as_of = date(2024, 12, 31)
    sessions = trading_sessions(as_of, 253)
    insert_series(
        repository,
        "AAPL",
        sessions,
        lambda index: 10.0 + index,
        reverse=True,
    )
    engine = TechnicalIndicatorEngine(repository, now_provider=lambda: TEST_NOW)

    snapshot = engine.calculate("AAPL", as_of=as_of).results["AAPL"]

    assert snapshot.as_of == as_of
    assert snapshot.sma[10].value == pytest.approx(257.5)
    assert snapshot.sma[20].value == pytest.approx(252.5)
    assert snapshot.sma[50].value == pytest.approx(237.5)
    assert snapshot.sma[150].value == pytest.approx(187.5)
    assert snapshot.sma[200].value == pytest.approx(162.5)


def test_insufficient_observations_do_not_produce_long_window_values(tmp_path) -> None:
    repository = create_repository(tmp_path)
    as_of = date(2024, 12, 31)
    sessions = trading_sessions(as_of, 100)
    insert_series(repository, "AAPL", sessions, lambda index: 20.0 + index)

    snapshot = TechnicalIndicatorEngine(
        repository, now_provider=lambda: TEST_NOW
    ).calculate("AAPL", as_of=as_of).results["AAPL"]

    assert snapshot.sma[10].available
    assert not snapshot.sma[200].available
    assert "missing observations" in snapshot.sma[200].reason
    assert not snapshot.high_52_week.available
    assert not snapshot.return_12m_pct.available


def test_atr_14_is_simple_mean_of_true_ranges(tmp_path) -> None:
    repository = create_repository(tmp_path)
    as_of = date(2024, 12, 31)
    sessions = trading_sessions(as_of, 15)
    for session in sessions:
        repository.upsert_many(
            [make_bar("AAPL", session, 10.0, high=12.0, low=9.0)],
            configuration=DATASET_CONFIGURATION,
        )

    snapshot = TechnicalIndicatorEngine(
        repository, now_provider=lambda: TEST_NOW
    ).calculate("AAPL", as_of=as_of).results["AAPL"]

    assert snapshot.atr_14.value == pytest.approx(3.0)
    assert snapshot.atr_14.observations == 14


def test_atr_requires_fourteen_true_ranges_and_prior_close(tmp_path) -> None:
    repository = create_repository(tmp_path)
    as_of = date(2024, 12, 31)
    sessions = trading_sessions(as_of, 14)
    insert_series(repository, "AAPL", sessions, lambda _: 10.0)

    snapshot = TechnicalIndicatorEngine(
        repository, now_provider=lambda: TEST_NOW
    ).calculate("AAPL", as_of=as_of).results["AAPL"]

    assert not snapshot.atr_14.available
    assert "missing observations" in snapshot.atr_14.reason


def test_52_week_high_low_distances_and_returns(tmp_path) -> None:
    repository = create_repository(tmp_path)
    as_of = date(2024, 12, 31)
    sessions = trading_sessions(as_of, 253)
    insert_series(repository, "AAPL", sessions, lambda index: 10.0 + index)

    snapshot = TechnicalIndicatorEngine(
        repository, now_provider=lambda: TEST_NOW
    ).calculate("AAPL", as_of=as_of).results["AAPL"]

    assert snapshot.high_52_week.value == pytest.approx(264.0)
    assert snapshot.low_52_week.value == pytest.approx(10.0)
    assert snapshot.distance_from_52_week_high_pct.value == pytest.approx(
        (262.0 / 264.0 - 1) * 100
    )
    assert snapshot.distance_from_52_week_low_pct.value == pytest.approx(
        (262.0 / 10.0 - 1) * 100
    )
    assert snapshot.daily_return_pct.value == pytest.approx((262.0 / 261.0 - 1) * 100)
    assert snapshot.return_3m_pct.value == pytest.approx((262.0 / 199.0 - 1) * 100)
    assert snapshot.return_6m_pct.value == pytest.approx((262.0 / 136.0 - 1) * 100)
    assert snapshot.return_12m_pct.value == pytest.approx((262.0 / 10.0 - 1) * 100)


def test_average_volume_and_close_times_volume_dollar_volume(tmp_path) -> None:
    repository = create_repository(tmp_path)
    as_of = date(2024, 12, 31)
    sessions = trading_sessions(as_of, 50)
    insert_series(repository, "AAPL", sessions, lambda index: 10.0 + index, volume=200)

    snapshot = TechnicalIndicatorEngine(
        repository, now_provider=lambda: TEST_NOW
    ).calculate("AAPL", as_of=as_of).results["AAPL"]

    assert snapshot.average_daily_volume_50.value == pytest.approx(200)
    assert snapshot.average_daily_dollar_volume_50.value == pytest.approx(
        sum((10 + index) * 200 for index in range(50)) / 50
    )


def test_relative_performance_weights_excess_returns_without_ranking(tmp_path) -> None:
    repository = create_repository(tmp_path)
    as_of = date(2024, 12, 31)
    sessions = trading_sessions(as_of, 253)
    insert_series(repository, "AAPL", sessions, lambda index: 10.0 + index)
    insert_series(repository, "SPY", sessions, lambda _: 100.0)

    snapshot = TechnicalIndicatorEngine(
        repository, now_provider=lambda: TEST_NOW
    ).calculate("AAPL", as_of=as_of).results["AAPL"]
    relative = snapshot.relative_performance

    expected = (
        relative.periods["3m"].stock_return_pct.value * 0.5
        + relative.periods["6m"].stock_return_pct.value * 0.3
        + relative.periods["12m"].stock_return_pct.value * 0.2
    )
    assert relative.periods["3m"].benchmark_return_pct.value == pytest.approx(0)
    assert relative.periods["3m"].excess_return_pct.value == pytest.approx(
        relative.periods["3m"].stock_return_pct.value
    )
    assert relative.weighted_excess_return_pct.value == pytest.approx(expected)


def test_multiple_tickers_are_calculated_from_one_repository_read(tmp_path) -> None:
    repository = create_repository(tmp_path)
    as_of = date(2024, 12, 31)
    sessions = trading_sessions(as_of, 20)
    insert_series(repository, "AAPL", sessions, lambda index: 10.0 + index)
    insert_series(repository, "MSFT", sessions, lambda index: 20.0 + index)
    insert_series(repository, "SPY", sessions, lambda index: 100.0 + index)

    result = TechnicalIndicatorEngine(
        repository, now_provider=lambda: TEST_NOW
    ).calculate(["AAPL", "MSFT"], as_of=as_of)

    assert set(result.results) == {"AAPL", "MSFT"}
    assert result.results["AAPL"].sma[10].available
    assert result.results["MSFT"].sma[10].available


def test_missing_observation_is_reported_and_invalidates_complete_windows(tmp_path) -> None:
    repository = create_repository(tmp_path)
    as_of = date(2024, 12, 31)
    sessions = trading_sessions(as_of, 253)
    missing = sessions[-5]
    insert_series(
        repository,
        "AAPL",
        sessions,
        lambda index: 10.0 + index,
        omitted={missing},
    )

    snapshot = TechnicalIndicatorEngine(
        repository, now_provider=lambda: TEST_NOW
    ).calculate("AAPL", as_of=as_of).results["AAPL"]

    assert missing in snapshot.data_quality.missing_sessions
    assert not snapshot.sma[10].available
    assert missing.isoformat() in snapshot.sma[10].reason
    assert not snapshot.atr_14.available
    assert not snapshot.average_daily_volume_50.available


def test_leading_and_trailing_coverage_remain_unverified(tmp_path) -> None:
    repository = create_repository(tmp_path)
    as_of = date(2024, 12, 31)
    sessions = trading_sessions(as_of, 30)
    insert_series(repository, "AAPL", sessions[5:-4], lambda index: 10.0 + index)

    snapshot = TechnicalIndicatorEngine(
        repository, now_provider=lambda: TEST_NOW
    ).calculate("AAPL", as_of=as_of).results["AAPL"]

    assert snapshot.data_quality.unverified_leading_sessions
    assert snapshot.data_quality.unverified_trailing_sessions
    assert not snapshot.data_quality.completeness_established
    assert not set(snapshot.data_quality.unverified_leading_sessions) & set(
        snapshot.data_quality.missing_sessions
    )


def test_stage3_coverage_and_validation_information_is_preserved(tmp_path) -> None:
    repository = create_repository(tmp_path)
    as_of = date(2024, 12, 31)
    sessions = trading_sessions(as_of, 20)
    gap = sessions[-5]
    insert_series(
        repository,
        "AAPL",
        sessions,
        lambda index: 10.0 + index,
        omitted={gap},
    )
    repository.persist_historical_result(
        HistoricalBarsResult(
            status=RetrievalStatus.PARTIAL,
            symbols={
                "AAPL": SymbolBarsResult(
                    symbol="AAPL",
                    status=RetrievalStatus.PARTIAL,
                    issues=("Stage 3 skipped one invalid bar.",),
                    missing_sessions=(gap,),
                    unverified_leading_sessions=(sessions[0] - timedelta(days=1),),
                    completeness_established=False,
                    coverage_notes=("Listing history is unavailable.",),
                )
            },
        ),
        sessions[0],
        as_of,
        source="alpaca",
    )

    snapshot = TechnicalIndicatorEngine(
        repository, now_provider=lambda: TEST_NOW
    ).calculate("AAPL", as_of=as_of).results["AAPL"]

    assert gap in snapshot.data_quality.missing_sessions
    assert "Stage 3 skipped one invalid bar." in snapshot.data_quality.validation_issues
    assert "Listing history is unavailable." in snapshot.data_quality.coverage_notes


def test_point_in_time_calculation_ignores_future_coverage_records(tmp_path) -> None:
    repository = create_repository(tmp_path)
    as_of = date(2024, 12, 31)
    sessions = trading_sessions(as_of, 20)
    insert_series(repository, "AAPL", sessions, lambda index: 10.0 + index)
    repository.persist_historical_result(
        HistoricalBarsResult(
            status=RetrievalStatus.PARTIAL,
            symbols={
                "AAPL": SymbolBarsResult(
                    symbol="AAPL",
                    status=RetrievalStatus.PARTIAL,
                    issues=("Retrieved after the historical cutoff.",),
                    coverage_notes=("Future coverage record.",),
                )
            },
        ),
        sessions[0],
        as_of,
        source="alpaca",
    )
    now = datetime.now(UTC)
    cutoff = now - timedelta(days=1)

    snapshot = TechnicalIndicatorEngine(
        repository, now_provider=lambda: now
    ).calculate(
        "AAPL",
        as_of=as_of,
        availability_as_of=cutoff,
    ).results["AAPL"]

    assert "Future coverage record." not in snapshot.data_quality.coverage_notes
    assert "Retrieved after the historical cutoff." not in snapshot.data_quality.validation_issues


def test_benchmark_returns_require_exact_matching_endpoint_dates(tmp_path) -> None:
    repository = create_repository(tmp_path)
    as_of = date(2024, 12, 31)
    sessions = trading_sessions(as_of, 253)
    insert_series(repository, "AAPL", sessions, lambda index: 10.0 + index)
    insert_series(
        repository,
        "SPY",
        sessions,
        lambda _: 100.0,
        omitted={sessions[-64]},
    )

    snapshot = TechnicalIndicatorEngine(
        repository, now_provider=lambda: TEST_NOW
    ).calculate("AAPL", as_of=as_of).results["AAPL"]

    relative = snapshot.relative_performance
    assert not relative.periods["3m"].benchmark_return_pct.available
    assert "missing aligned endpoint" in relative.periods["3m"].benchmark_return_pct.reason
    assert not relative.periods["3m"].excess_return_pct.available
    assert not relative.weighted_excess_return_pct.available


def test_incomplete_current_session_candle_is_excluded(tmp_path) -> None:
    as_of = date(2024, 1, 4)
    now = datetime(2024, 1, 4, 15, tzinfo=UTC)
    repository = create_repository(tmp_path)
    prior_session = date(2024, 1, 3)
    repository.upsert_many(
        [
            make_bar("AAPL", prior_session, 10.0),
            make_bar("AAPL", as_of, 1000.0),
            make_bar("SPY", prior_session, 100.0),
            make_bar("SPY", as_of, 1000.0),
        ],
        configuration=DATASET_CONFIGURATION,
    )

    snapshot = TechnicalIndicatorEngine(
        repository, now_provider=lambda: now
    ).calculate("AAPL", as_of=as_of).results["AAPL"]

    assert snapshot.as_of == prior_session
    assert snapshot.sma[10].value is None
    assert snapshot.data_quality.unverified_trailing_sessions == ()


def test_future_observations_from_repository_are_never_used() -> None:
    as_of = date(2024, 12, 31)
    past_session = trading_sessions(as_of, 1)[0]
    future_sessions = [
        session.date()
        for session in get_calendar("XNYS").sessions_in_range("2025-01-02", "2025-01-08")
    ]
    bars = [make_bar("AAPL", past_session, 10.0)] + [
        make_bar("AAPL", session, 1000.0 + index)
        for index, session in enumerate(future_sessions)
    ]

    class UnfilteredRepository:
        def get_candles(self, symbols, start=None, end=None):
            return tuple(bars)

        def get_coverage_records(self, symbol):
            return ()

        def get_dataset_metadata(self):
            return DatasetMetadata(
                provider="alpaca",
                feed="iex",
                adjustment="split",
                timeframe="1Day",
                initialized_at=datetime(2024, 1, 1, tzinfo=UTC),
            )

    snapshot = TechnicalIndicatorEngine(
        UnfilteredRepository(), now_provider=lambda: TEST_NOW
    ).calculate("AAPL", as_of=as_of).results["AAPL"]

    assert snapshot.as_of == as_of
    assert not snapshot.daily_return_pct.available


def test_price_basis_is_reported_as_split_adjusted(tmp_path) -> None:
    repository = create_repository(tmp_path)
    as_of = date(2024, 12, 31)
    sessions = trading_sessions(as_of, 10)
    insert_series(repository, "AAPL", sessions, lambda index: 10.0 + index)

    snapshot = TechnicalIndicatorEngine(
        repository, now_provider=lambda: TEST_NOW
    ).calculate("AAPL", as_of=as_of).results["AAPL"]

    assert snapshot.price_basis == "split_adjusted"


def test_indicator_engine_rejects_unknown_dataset_adjustment(tmp_path) -> None:
    path = tmp_path / "legacy.sqlite"
    database = SQLiteDatabase(f"sqlite:///{path}")
    repository = SQLiteHistoricalCandleRepository(
        database,
        dataset_configuration=DATASET_CONFIGURATION,
    )
    repository.upsert_many(
        [make_bar("AAPL", date(2024, 12, 31), 10.0)],
        configuration=DATASET_CONFIGURATION,
    )
    with database.transaction() as connection:
        connection.execute("DELETE FROM historical_dataset_metadata WHERE id = 1")

    with pytest.raises(IndicatorConfigurationError, match="metadata is unknown"):
        TechnicalIndicatorEngine(
            repository, now_provider=lambda: TEST_NOW
        ).calculate("AAPL", as_of=date(2024, 12, 31))


def test_indicator_engine_rejects_raw_dataset_adjustment(tmp_path) -> None:
    path = tmp_path / "raw.sqlite"
    database = SQLiteDatabase(f"sqlite:///{path}")
    repository = SQLiteHistoricalCandleRepository(
        database,
        dataset_configuration=DATASET_CONFIGURATION,
    )
    repository.upsert_many(
        [make_bar("AAPL", date(2024, 12, 31), 10.0)],
        configuration=DATASET_CONFIGURATION,
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE historical_dataset_metadata SET adjustment = 'raw' WHERE id = 1"
        )

    with pytest.raises(IndicatorConfigurationError, match="require split-adjusted"):
        TechnicalIndicatorEngine(
            repository, now_provider=lambda: TEST_NOW
        ).calculate("AAPL", as_of=date(2024, 12, 31))
