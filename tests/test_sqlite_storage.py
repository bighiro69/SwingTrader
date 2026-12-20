from datetime import date, datetime, timezone
import sqlite3

import pytest

from swing_trader.data.historical_bars import (
    DailyBar,
    HistoricalDataConfiguration,
    HistoricalBarsResult,
    RetrievalStatus,
    SymbolBarsResult,
)
from swing_trader.storage import (
    DataIntegrityError,
    DatasetConfigurationError,
    SQLiteDatabase,
    SQLiteHistoricalCandleRepository,
    StorageConfigurationError,
    StorageError,
)

UTC = timezone.utc
DATASET_CONFIGURATION = HistoricalDataConfiguration(
    provider="alpaca",
    feed="iex",
    adjustment="split",
)


def create_repository(tmp_path) -> tuple[SQLiteDatabase, SQLiteHistoricalCandleRepository]:
    path = tmp_path / "market-data" / "history.sqlite"
    database = SQLiteDatabase(f"sqlite:///{path}")
    repository = SQLiteHistoricalCandleRepository(
        database,
        dataset_configuration=DATASET_CONFIGURATION,
    )
    return database, repository


def candle(
    symbol: str = "AAPL",
    day: int = 3,
    *,
    timestamp: datetime | None = None,
    open_price: float = 10.0,
    high: float = 12.0,
    low: float = 9.0,
    close: float = 11.0,
    volume: float = 100.0,
    vwap: float | None = 10.5,
    trade_count: int | None = 25,
) -> DailyBar:
    return DailyBar(
        symbol=symbol,
        timestamp=timestamp or datetime(2024, 1, day, tzinfo=UTC),
        open=open_price,
        high=high,
        low=low,
        close=close,
        volume=volume,
        vwap=vwap,
        trade_count=trade_count,
    )


def test_database_initialization_creates_tables_and_indexes(tmp_path) -> None:
    database, _ = create_repository(tmp_path)

    with sqlite3.connect(database.path) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        indexes = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }

    assert {
        "historical_candles",
        "candle_corrections",
        "historical_retrieval_coverage",
        "historical_dataset_metadata",
    } <= tables
    assert "idx_historical_candles_timestamp" in indexes
    assert "idx_candle_corrections_symbol_timestamp" in indexes
    assert "idx_retrieval_coverage_symbol_range" in indexes
    with sqlite3.connect(database.path) as connection:
        candle_info = connection.execute(
            "PRAGMA table_info(historical_candles)"
        ).fetchall()
        primary_key_columns = [
            row[1]
            for row in sorted(
                candle_info,
                key=lambda row: row[5] or 99,
            )
            if row[5]
        ]
        candle_columns = {row[1] for row in candle_info}
        audit_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(candle_corrections)")
        }
    assert primary_key_columns == ["symbol", "timestamp"]
    assert {
        "symbol",
        "timestamp",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "vwap",
        "trade_count",
        "created_at",
        "updated_at",
    } <= candle_columns
    assert {
        "symbol",
        "candle_timestamp",
        "previous_values",
        "new_values",
        "detected_at",
        "source",
    } <= audit_columns
    _, repository = create_repository(tmp_path)
    metadata = repository.get_dataset_metadata()
    assert metadata is not None
    assert metadata.provider == "alpaca"
    assert metadata.feed == "iex"
    assert metadata.adjustment == "split"
    assert metadata.timeframe == "1Day"
    assert metadata.initialized_at.tzinfo is not None


def test_single_and_multiple_symbol_insertion(tmp_path) -> None:
    _, repository = create_repository(tmp_path)

    first = repository.upsert_many(
        [candle()], configuration=DATASET_CONFIGURATION
    )
    multi = repository.upsert_many(
        [candle("MSFT", day=3), candle("AAPL", day=4)],
        configuration=DATASET_CONFIGURATION,
    )

    assert (first.inserted, first.updated, first.unchanged) == (1, 0, 0)
    assert (multi.inserted, multi.updated, multi.unchanged) == (2, 0, 0)
    assert len(repository.get_candles(["AAPL", "MSFT"])) == 3


def test_identical_upsert_does_not_update_or_audit(tmp_path) -> None:
    database, repository = create_repository(tmp_path)
    original = candle()
    repository.upsert_many(
        [original], configuration=DATASET_CONFIGURATION, source="alpaca"
    )

    with database.connection() as connection:
        before = connection.execute(
            "SELECT created_at, updated_at FROM historical_candles WHERE symbol = ?",
            ("AAPL",),
        ).fetchone()

    summary = repository.upsert_many(
        [original], configuration=DATASET_CONFIGURATION, source="alpaca"
    )

    with database.connection() as connection:
        after = connection.execute(
            "SELECT created_at, updated_at FROM historical_candles WHERE symbol = ?",
            ("AAPL",),
        ).fetchone()

    assert (summary.inserted, summary.updated, summary.unchanged) == (0, 0, 1)
    assert tuple(before) == tuple(after)
    assert repository.get_correction_audit("AAPL") == ()


def test_corrected_candle_updates_and_records_previous_and_new_values(tmp_path) -> None:
    _, repository = create_repository(tmp_path)
    repository.upsert_many(
        [candle()], configuration=DATASET_CONFIGURATION, source="alpaca"
    )
    corrected = candle(close=11.25, volume=120.0, vwap=10.75)

    summary = repository.upsert_many(
        [corrected], configuration=DATASET_CONFIGURATION, source="alpaca-sip"
    )

    stored = repository.get_latest_candle("AAPL")
    audit = repository.get_correction_audit("AAPL")
    assert (summary.inserted, summary.updated, summary.unchanged) == (0, 1, 0)
    assert stored is not None
    assert stored.close == 11.25
    assert len(audit) == 1
    assert audit[0]["previous_values"]["close"] == 11.0
    assert audit[0]["new_values"]["close"] == 11.25
    assert audit[0]["source"] == "alpaca-sip"
    assert audit[0]["detected_at"].tzinfo is not None


def test_identical_duplicates_in_one_batch_are_collapsed(tmp_path) -> None:
    _, repository = create_repository(tmp_path)

    summary = repository.upsert_many(
        [candle(), candle()], configuration=DATASET_CONFIGURATION
    )

    assert summary.inserted == 1
    assert len(repository.get_candles("AAPL")) == 1


def test_conflicting_duplicates_in_one_batch_are_rejected(tmp_path) -> None:
    _, repository = create_repository(tmp_path)

    with pytest.raises(DataIntegrityError, match="Conflicting duplicate candle"):
        repository.upsert_many(
            [candle(), candle(close=11.5)],
            configuration=DATASET_CONFIGURATION,
        )

    assert repository.get_candles("AAPL") == ()


def test_batch_failure_rolls_back_all_candle_writes(tmp_path) -> None:
    database, repository = create_repository(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_msft BEFORE INSERT ON historical_candles
            WHEN NEW.symbol = 'MSFT'
            BEGIN
                SELECT RAISE(ABORT, 'forced test failure');
            END
            """
        )

    with pytest.raises(StorageError, match="transaction failed"):
        repository.upsert_many(
            [candle("AAPL"), candle("MSFT")],
            configuration=DATASET_CONFIGURATION,
        )

    assert repository.get_candles(["AAPL", "MSFT"]) == ()


def test_coverage_and_candles_roll_back_together(tmp_path) -> None:
    database, repository = create_repository(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_msft BEFORE INSERT ON historical_candles
            WHEN NEW.symbol = 'MSFT'
            BEGIN
                SELECT RAISE(ABORT, 'forced test failure');
            END
            """
        )
    result = HistoricalBarsResult(
        status=RetrievalStatus.SUCCESS,
        symbols={
            "AAPL": SymbolBarsResult(
                symbol="AAPL",
                status=RetrievalStatus.SUCCESS,
                bars=(candle("AAPL"),),
            ),
            "MSFT": SymbolBarsResult(
                symbol="MSFT",
                status=RetrievalStatus.SUCCESS,
                bars=(candle("MSFT"),),
            ),
        },
    )

    with pytest.raises(StorageError, match="transaction failed"):
        repository.persist_historical_result(
            result, date(2024, 1, 3), date(2024, 1, 3)
        )

    assert repository.get_candles(["AAPL", "MSFT"]) == ()
    assert repository.get_coverage_records("AAPL") == ()
    assert repository.get_coverage_records("MSFT") == ()


def test_date_range_queries_return_multiple_symbols_chronologically(tmp_path) -> None:
    _, repository = create_repository(tmp_path)
    repository.upsert_many(
        [
            candle("AAPL", day=3),
            candle("MSFT", day=4),
            candle("AAPL", day=5),
        ],
        configuration=DATASET_CONFIGURATION,
    )

    filtered = repository.get_candles(
        ["AAPL", "MSFT"], start=date(2024, 1, 4), end=date(2024, 1, 5)
    )
    latest = repository.get_latest_candle("AAPL")

    assert [(item.symbol, item.timestamp.date()) for item in filtered] == [
        ("MSFT", date(2024, 1, 4)),
        ("AAPL", date(2024, 1, 5)),
    ]
    assert latest is not None and latest.timestamp.date() == date(2024, 1, 5)


def test_timestamps_are_normalized_and_retrieved_as_utc(tmp_path) -> None:
    database, repository = create_repository(tmp_path)
    local_timestamp = datetime.fromisoformat("2024-01-03T00:00:00-05:00")
    repository.upsert_many(
        [candle(timestamp=local_timestamp)],
        configuration=DATASET_CONFIGURATION,
    )

    stored = repository.get_latest_candle("AAPL")
    with database.connection() as connection:
        stored_timestamp = connection.execute(
            "SELECT timestamp FROM historical_candles WHERE symbol = ?",
            ("AAPL",),
        ).fetchone()[0]

    assert stored is not None
    assert stored.timestamp == datetime(2024, 1, 3, 5, tzinfo=UTC)
    assert stored_timestamp == "2024-01-03T05:00:00.000000Z"


@pytest.mark.parametrize(
    "invalid",
    [
        candle(timestamp=datetime(2024, 1, 3)),
        candle(open_price=0),
        candle(high=8),
        candle(volume=-1),
        candle(vwap=0),
        candle(trade_count=-1),
    ],
)
def test_invalid_records_are_rejected_before_writing(tmp_path, invalid: DailyBar) -> None:
    _, repository = create_repository(tmp_path)

    with pytest.raises(DataIntegrityError):
        repository.upsert_many(
            [candle("MSFT"), invalid],
            configuration=DATASET_CONFIGURATION,
        )

    assert repository.get_candles(["AAPL", "MSFT"]) == ()


def test_conflicting_duplicate_batch_does_not_partially_write(tmp_path) -> None:
    _, repository = create_repository(tmp_path)

    with pytest.raises(DataIntegrityError):
        repository.upsert_many(
            [candle("MSFT"), candle("AAPL"), candle(close=11.75)],
            configuration=DATASET_CONFIGURATION,
        )

    assert repository.get_candles(["AAPL", "MSFT"]) == ()


def test_retrieval_coverage_metadata_is_persisted(tmp_path) -> None:
    _, repository = create_repository(tmp_path)
    symbol_result = SymbolBarsResult(
        symbol="AAPL",
        status=RetrievalStatus.PARTIAL,
        bars=(candle(),),
        issues=("One invalid bar was skipped.",),
        missing_sessions=(date(2024, 1, 4),),
        unverified_leading_sessions=(date(2024, 1, 2),),
        unverified_trailing_sessions=(date(2024, 1, 5),),
        completeness_established=False,
        coverage_notes=("Listing history is unavailable.",),
    )

    repository.persist_historical_result(
        HistoricalBarsResult(
            status=RetrievalStatus.PARTIAL,
            symbols={"AAPL": symbol_result},
        ),
        date(2024, 1, 2),
        date(2024, 1, 5),
        source="alpaca",
    )

    coverage = repository.get_coverage_records("AAPL")
    assert len(coverage) == 1
    assert coverage[0].status is RetrievalStatus.PARTIAL
    assert coverage[0].completeness_established is False
    assert coverage[0].missing_sessions == (date(2024, 1, 4),)
    assert coverage[0].unverified_leading_sessions == (date(2024, 1, 2),)
    assert coverage[0].unverified_trailing_sessions == (date(2024, 1, 5),)
    assert coverage[0].issues == ("One invalid bar was skipped.",)
    assert coverage[0].provider == "alpaca"


def test_unstored_sessions_are_returned_as_retrieval_candidates(tmp_path) -> None:
    _, repository = create_repository(tmp_path)
    repository.upsert_many(
        [candle(day=3), candle(day=5)],
        configuration=DATASET_CONFIGURATION,
    )

    candidates = repository.get_unstored_sessions(
        "AAPL", date(2024, 1, 3), date(2024, 1, 5)
    )

    assert candidates == (date(2024, 1, 4),)


def test_data_persists_after_database_reconnection(tmp_path) -> None:
    database, repository = create_repository(tmp_path)
    repository.upsert_many([candle()], configuration=DATASET_CONFIGURATION)
    original_metadata = repository.get_dataset_metadata()

    reconnected_repository = SQLiteHistoricalCandleRepository(
        SQLiteDatabase(database.database_url)
    )

    assert reconnected_repository.get_latest_candle("AAPL") == candle()
    assert reconnected_repository.get_dataset_metadata() == original_metadata


@pytest.mark.parametrize(
    "configuration",
    [
        HistoricalDataConfiguration(provider="alpaca", feed="iex", adjustment="raw"),
        HistoricalDataConfiguration(provider="alpaca", feed="sip", adjustment="split"),
        HistoricalDataConfiguration(
            provider="alpaca",
            feed="iex",
            adjustment="split",
            timeframe="1Hour",
        ),
    ],
)
def test_configuration_mismatches_reject_persistence_without_writes(
    tmp_path,
    configuration: HistoricalDataConfiguration,
) -> None:
    _, repository = create_repository(tmp_path)
    repository.upsert_many(
        [candle()], configuration=DATASET_CONFIGURATION
    )
    candles_before = repository.get_candles("AAPL")
    metadata_before = repository.get_dataset_metadata()
    result = HistoricalBarsResult(
        status=RetrievalStatus.SUCCESS,
        symbols={
            "AAPL": SymbolBarsResult(
                symbol="AAPL",
                status=RetrievalStatus.SUCCESS,
                bars=(candle(close=12.0),),
            )
        },
        configuration=configuration,
    )

    with pytest.raises(DatasetConfigurationError, match="does not match"):
        repository.persist_historical_result(
            result, date(2024, 1, 3), date(2024, 1, 3)
        )

    assert repository.get_candles("AAPL") == candles_before
    assert repository.get_dataset_metadata() == metadata_before


def test_matching_configuration_allows_persistence(tmp_path) -> None:
    _, repository = create_repository(tmp_path)
    result = HistoricalBarsResult(
        status=RetrievalStatus.SUCCESS,
        symbols={
            "AAPL": SymbolBarsResult(
                symbol="AAPL",
                status=RetrievalStatus.SUCCESS,
                bars=(candle(),),
            )
        },
        configuration=DATASET_CONFIGURATION,
    )

    summary = repository.persist_historical_result(
        result, date(2024, 1, 3), date(2024, 1, 3)
    )

    assert summary.inserted == 1
    assert len(repository.get_candles("AAPL")) == 1


def test_populated_legacy_database_remains_unknown_and_is_not_overwritten(
    tmp_path,
) -> None:
    database, repository = create_repository(tmp_path)
    original = candle(close=11.0)
    repository.upsert_many([original], configuration=DATASET_CONFIGURATION)
    with database.transaction() as connection:
        connection.execute("DELETE FROM historical_dataset_metadata WHERE id = 1")

    legacy_repository = SQLiteHistoricalCandleRepository(
        database,
        dataset_configuration=DATASET_CONFIGURATION,
    )

    assert legacy_repository.get_dataset_metadata() is None
    assert legacy_repository.get_latest_candle("AAPL") == original
    with pytest.raises(DatasetConfigurationError, match="metadata is unknown"):
        legacy_repository.persist_historical_result(
            HistoricalBarsResult(
                status=RetrievalStatus.SUCCESS,
                symbols={
                    "AAPL": SymbolBarsResult(
                        symbol="AAPL",
                        status=RetrievalStatus.SUCCESS,
                        bars=(candle(close=12.0),),
                    )
                },
                configuration=DATASET_CONFIGURATION,
            ),
            date(2024, 1, 3),
            date(2024, 1, 3),
        )
    assert legacy_repository.get_latest_candle("AAPL") == original


def test_direct_upsert_rejects_unknown_or_mismatched_configuration(tmp_path) -> None:
    _, repository = create_repository(tmp_path)

    with pytest.raises(DatasetConfigurationError, match="does not match"):
        repository.upsert_many(
            [candle()],
            configuration=HistoricalDataConfiguration(
                provider="alpaca",
                feed="iex",
                adjustment="raw",
            ),
        )

    assert repository.get_candles("AAPL") == ()


def test_database_url_rejects_non_sqlite_backends() -> None:
    with pytest.raises(StorageConfigurationError, match="sqlite"):
        SQLiteDatabase("postgresql://localhost/swing_trader")
