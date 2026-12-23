from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import json
import logging
import math
import re
import sqlite3
from pathlib import Path
from typing import Iterator, Mapping, Sequence

from swing_trader.config import (
    HISTORICAL_PRICE_ADJUSTMENT,
    PROJECT_ROOT,
    get_settings,
)
from swing_trader.data.historical_bars import (
    DailyBar,
    HistoricalDataConfiguration,
    HistoricalBarsResult,
    RetrievalStatus,
    completed_trading_sessions,
)
from swing_trader.storage.repository import (
    CoverageRecord,
    DatasetMetadata,
    HistoricalCandleRepository,
    UpsertSummary,
)


logger = logging.getLogger(__name__)
UTC = timezone.utc
SYMBOL_PATTERN = re.compile(r"^[A-Z][A-Z0-9]*(?:[.-][A-Z0-9]+)*$")
CANDLE_VALUE_COLUMNS = ("open", "high", "low", "close", "volume", "vwap", "trade_count")


class StorageError(RuntimeError):
    """A database operation failed."""


class StorageConfigurationError(StorageError):
    """The configured SQLite database location is invalid."""


class DataIntegrityError(StorageError):
    """Incoming records conflict or violate persistence constraints."""


class DatasetConfigurationError(StorageConfigurationError):
    """Historical data configuration is unknown or conflicts with the dataset."""


def _utc_isoformat(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _date_boundary(value: date, *, end_exclusive: bool = False) -> str:
    if not isinstance(value, date) or isinstance(value, datetime):
        raise ValueError("Date filters must be calendar dates, not datetimes")
    if end_exclusive:
        value += timedelta(days=1)
    return datetime.combine(value, time.min, tzinfo=UTC).isoformat(
        timespec="microseconds"
    ).replace("+00:00", "Z")


def _database_path(database_url: str) -> Path:
    prefix = "sqlite:///"
    if not database_url.startswith(prefix):
        raise StorageConfigurationError("DATABASE_URL must use the sqlite:/// scheme")

    configured_path = database_url[len(prefix) :]
    if not configured_path or configured_path == ":memory:":
        raise StorageConfigurationError(
            "DATABASE_URL must identify a file-backed SQLite database"
        )
    if "?" in configured_path or "#" in configured_path:
        raise StorageConfigurationError("SQLite URL query and fragment options are unsupported")

    path = Path(configured_path).expanduser()
    return path if path.is_absolute() else PROJECT_ROOT / path


def _default_dataset_configuration() -> HistoricalDataConfiguration:
    settings = get_settings()
    return HistoricalDataConfiguration(feed=settings.alpaca_data_feed)


class SQLiteDatabase:
    """SQLite connection and transaction boundary."""

    def __init__(self, database_url: str | None = None) -> None:
        self.database_url = (
            get_settings().database_url if database_url is None else database_url
        )
        self.path = _database_path(self.database_url)

    def _connect(self) -> sqlite3.Connection:
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(self.path, timeout=30.0)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 30000")
            return connection
        except sqlite3.Error as exc:
            if connection is not None:
                connection.close()
            logger.error("Could not open the SQLite database")
            raise StorageError("Could not open the SQLite database") from exc

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            yield connection
        except sqlite3.Error as exc:
            logger.error("SQLite query failed")
            raise StorageError("SQLite query failed") from exc
        finally:
            connection.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except sqlite3.Error as exc:
            connection.rollback()
            logger.error("SQLite transaction failed; all changes were rolled back")
            raise StorageError("SQLite transaction failed") from exc
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize(
        self,
        configuration: HistoricalDataConfiguration | None = None,
    ) -> None:
        configuration = configuration or _default_dataset_configuration()
        if configuration.adjustment != HISTORICAL_PRICE_ADJUSTMENT:
            raise DatasetConfigurationError(
                "New historical datasets must use the configured split adjustment."
            )
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.transaction() as connection:
                candle_table_exists = connection.execute(
                    """
                    SELECT 1 FROM sqlite_master
                    WHERE type = 'table' AND name = 'historical_candles'
                    """
                ).fetchone() is not None
                existing_candles = (
                    connection.execute(
                        "SELECT 1 FROM historical_candles LIMIT 1"
                    ).fetchone()
                    is not None
                    if candle_table_exists
                    else False
                )
                for statement in _SCHEMA_STATEMENTS:
                    connection.execute(statement)
                coverage_columns = {row["name"] for row in connection.execute(
                    "PRAGMA table_info(historical_retrieval_coverage)").fetchall()}
                if "source_retrieved_at" not in coverage_columns:
                    connection.execute("ALTER TABLE historical_retrieval_coverage ADD COLUMN source_retrieved_at TEXT")
                has_metadata = connection.execute(
                    "SELECT 1 FROM historical_dataset_metadata WHERE id = 1"
                ).fetchone() is not None
                if not has_metadata and not existing_candles:
                    initialized_at = _utc_isoformat(datetime.now(UTC))
                    connection.execute(
                        """
                        INSERT INTO historical_dataset_metadata (
                            id, provider, feed, adjustment, timeframe, initialized_at
                        ) VALUES (1, ?, ?, ?, ?, ?)
                        """,
                        (
                            configuration.provider,
                            configuration.feed,
                            configuration.adjustment,
                            configuration.timeframe,
                            initialized_at,
                        ),
                    )
                elif not has_metadata:
                    logger.warning(
                        "Historical candles exist without dataset metadata; "
                        "treating the dataset configuration as unknown"
                    )
        except OSError as exc:
            logger.error("Could not create the SQLite database directory")
            raise StorageError("Could not create the SQLite database directory") from exc


_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS historical_candles (
        symbol TEXT NOT NULL CHECK (length(symbol) > 0),
        timestamp TEXT NOT NULL,
        open REAL NOT NULL CHECK (open > 0),
        high REAL NOT NULL CHECK (high > 0),
        low REAL NOT NULL CHECK (low > 0),
        close REAL NOT NULL CHECK (close > 0),
        volume REAL NOT NULL CHECK (volume >= 0),
        vwap REAL CHECK (vwap IS NULL OR vwap > 0),
        trade_count INTEGER CHECK (trade_count IS NULL OR trade_count >= 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (symbol, timestamp),
        CHECK (high >= open AND high >= low AND high >= close),
        CHECK (low <= open AND low <= high AND low <= close)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_historical_candles_timestamp
    ON historical_candles(timestamp)
    """,
    """
    CREATE TABLE IF NOT EXISTS candle_corrections (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol TEXT NOT NULL,
        candle_timestamp TEXT NOT NULL,
        previous_values TEXT NOT NULL,
        new_values TEXT NOT NULL,
        detected_at TEXT NOT NULL,
        source TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_candle_corrections_symbol_timestamp
    ON candle_corrections(symbol, candle_timestamp)
    """,
    """
    CREATE TABLE IF NOT EXISTS historical_retrieval_coverage (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol TEXT NOT NULL,
        requested_start TEXT NOT NULL,
        requested_end TEXT NOT NULL,
        retrieval_status TEXT NOT NULL,
        completeness_established INTEGER NOT NULL CHECK (completeness_established IN (0, 1)),
        missing_sessions TEXT NOT NULL,
        unverified_leading_sessions TEXT NOT NULL,
        unverified_trailing_sessions TEXT NOT NULL,
        unverified_sessions TEXT NOT NULL,
        validation_issues TEXT NOT NULL,
        coverage_notes TEXT NOT NULL,
        provider TEXT,
        recorded_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_retrieval_coverage_symbol_range
    ON historical_retrieval_coverage(symbol, requested_start, requested_end)
    """,
    """
    CREATE TABLE IF NOT EXISTS historical_dataset_metadata (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        provider TEXT NOT NULL,
        feed TEXT NOT NULL,
        adjustment TEXT NOT NULL,
        timeframe TEXT NOT NULL,
        initialized_at TEXT NOT NULL
    )
    """,
)


@dataclass(frozen=True)
class _PreparedCandle:
    symbol: str
    timestamp: datetime
    values: tuple[float | int | None, ...]


class SQLiteHistoricalCandleRepository(HistoricalCandleRepository):
    """SQLite implementation of the historical-candle repository contract."""

    def __init__(
        self,
        database: SQLiteDatabase,
        dataset_configuration: HistoricalDataConfiguration | None = None,
    ) -> None:
        self._database = database
        self._dataset_configuration = (
            dataset_configuration or _default_dataset_configuration()
        )
        self._database.initialize(self._dataset_configuration)

    def upsert_many(
        self,
        candles: Sequence[DailyBar],
        *,
        configuration: HistoricalDataConfiguration,
        source: str | None = None,
    ) -> UpsertSummary:
        prepared = self._prepare_batch(candles)
        recorded_at = _utc_isoformat(datetime.now(UTC))
        with self._database.transaction() as connection:
            self._verify_dataset_configuration(connection, configuration)
            return self._upsert_prepared(connection, prepared, source, recorded_at)

    def persist_historical_result(
        self,
        result: HistoricalBarsResult,
        requested_start: date,
        requested_end: date,
        *,
        source: str | None = None,
    ) -> UpsertSummary:
        start_value = _date_boundary(requested_start)
        end_value = _date_boundary(requested_end)
        if start_value > end_value:
            raise ValueError("requested_start must be on or before requested_end")

        candles: list[DailyBar] = []
        for key, symbol_result in result.symbols.items():
            if key != symbol_result.symbol:
                raise DataIntegrityError("Coverage result key does not match its symbol")
            for candle in symbol_result.bars:
                if candle.symbol != symbol_result.symbol:
                    raise DataIntegrityError("Candle symbol does not match its coverage result")
                candles.append(candle)
        prepared = self._prepare_batch(candles)
        recorded_at = _utc_isoformat(datetime.now(UTC))

        with self._database.transaction() as connection:
            self._verify_dataset_configuration(connection, result.configuration)
            summary = self._upsert_prepared(connection, prepared, source, recorded_at)
            for symbol_result in result.symbols.values():
                connection.execute(
                    """
                    INSERT INTO historical_retrieval_coverage (
                        symbol, requested_start, requested_end, retrieval_status,
                        completeness_established, missing_sessions,
                        unverified_leading_sessions, unverified_trailing_sessions,
                        unverified_sessions, validation_issues, coverage_notes,
                        provider, recorded_at, source_retrieved_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        symbol_result.symbol,
                        requested_start.isoformat(),
                        requested_end.isoformat(),
                        symbol_result.status.value,
                        int(symbol_result.completeness_established),
                        _json_dates(symbol_result.missing_sessions),
                        _json_dates(symbol_result.unverified_leading_sessions),
                        _json_dates(symbol_result.unverified_trailing_sessions),
                        _json_dates(symbol_result.unverified_sessions),
                        json.dumps(symbol_result.issues, separators=(",", ":")),
                        json.dumps(symbol_result.coverage_notes, separators=(",", ":")),
                        source,
                        recorded_at,
                        _utc_isoformat(result.retrieved_at) if result.retrieved_at else None,
                    ),
                )
        return summary

    def get_candles(
        self,
        symbols: str | Sequence[str],
        start: date | None = None,
        end: date | None = None,
    ) -> tuple[DailyBar, ...]:
        requested = [symbols] if isinstance(symbols, str) else list(symbols)
        normalized = tuple(dict.fromkeys(_normalize_symbol(symbol) for symbol in requested))
        if not normalized:
            return ()
        if start is not None and end is not None and start > end:
            raise ValueError("start must be on or before end")

        clauses = [f"symbol IN ({','.join('?' for _ in normalized)})"]
        parameters: list[object] = list(normalized)
        if start is not None:
            clauses.append("timestamp >= ?")
            parameters.append(_date_boundary(start))
        if end is not None:
            clauses.append("timestamp < ?")
            parameters.append(_date_boundary(end, end_exclusive=True))
        query = (
            "SELECT symbol, timestamp, open, high, low, close, volume, vwap, trade_count "
            "FROM historical_candles WHERE "
            + " AND ".join(clauses)
            + " ORDER BY timestamp ASC, symbol ASC"
        )
        with self._database.connection() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return tuple(_row_to_candle(row) for row in rows)

    def get_latest_candle(self, symbol: str) -> DailyBar | None:
        normalized = _normalize_symbol(symbol)
        with self._database.connection() as connection:
            row = connection.execute(
                """
                SELECT symbol, timestamp, open, high, low, close, volume, vwap, trade_count
                FROM historical_candles
                WHERE symbol = ?
                ORDER BY timestamp DESC
                LIMIT 1
                """,
                (normalized,),
            ).fetchone()
        return _row_to_candle(row) if row is not None else None

    def get_unstored_sessions(
        self,
        symbol: str,
        start: date,
        end: date,
    ) -> tuple[date, ...]:
        expected = completed_trading_sessions(start, end)
        existing_dates = {
            candle.timestamp.date()
            for candle in self.get_candles(symbol, start=start, end=end)
        }
        return tuple(sorted(expected - existing_dates))

    def get_coverage_records(self, symbol: str) -> tuple[CoverageRecord, ...]:
        normalized = _normalize_symbol(symbol)
        with self._database.connection() as connection:
            rows = connection.execute(
                """
                SELECT symbol, requested_start, requested_end, retrieval_status,
                       completeness_established, missing_sessions,
                       unverified_leading_sessions, unverified_trailing_sessions,
                       unverified_sessions, validation_issues, coverage_notes,
                       provider, recorded_at, source_retrieved_at
                FROM historical_retrieval_coverage
                WHERE symbol = ?
                ORDER BY recorded_at ASC, id ASC
                """,
                (normalized,),
            ).fetchall()
        return tuple(_row_to_coverage(row) for row in rows)

    def get_dataset_metadata(self) -> DatasetMetadata | None:
        with self._database.connection() as connection:
            row = connection.execute(
                """
                SELECT provider, feed, adjustment, timeframe, initialized_at
                FROM historical_dataset_metadata
                WHERE id = 1
                """
            ).fetchone()
        if row is None:
            return None
        return DatasetMetadata(
            provider=row["provider"],
            feed=row["feed"],
            adjustment=row["adjustment"],
            timeframe=row["timeframe"],
            initialized_at=_parse_utc(row["initialized_at"]),
        )

    def get_correction_audit(self, symbol: str) -> tuple[Mapping[str, object], ...]:
        normalized = _normalize_symbol(symbol)
        with self._database.connection() as connection:
            rows = connection.execute(
                """
                SELECT symbol, candle_timestamp, previous_values, new_values,
                       detected_at, source
                FROM candle_corrections
                WHERE symbol = ?
                ORDER BY detected_at ASC, id ASC
                """,
                (normalized,),
            ).fetchall()
        return tuple(
            {
                "symbol": row["symbol"],
                "candle_timestamp": _parse_utc(row["candle_timestamp"]),
                "previous_values": json.loads(row["previous_values"]),
                "new_values": json.loads(row["new_values"]),
                "detected_at": _parse_utc(row["detected_at"]),
                "source": row["source"],
            }
            for row in rows
        )

    def _prepare_batch(self, candles: Sequence[DailyBar]) -> tuple[_PreparedCandle, ...]:
        prepared_by_key: dict[tuple[str, datetime], _PreparedCandle] = {}
        for candle in candles:
            prepared = _prepare_candle(candle)
            key = (prepared.symbol, prepared.timestamp)
            existing = prepared_by_key.get(key)
            if existing is not None and existing.values != prepared.values:
                raise DataIntegrityError(
                    "Conflicting duplicate candle in incoming batch: "
                    f"{prepared.symbol} {prepared.timestamp.isoformat()}"
                )
            prepared_by_key[key] = prepared
        return tuple(prepared_by_key.values())

    @staticmethod
    def _verify_dataset_configuration(
        connection: sqlite3.Connection,
        configuration: HistoricalDataConfiguration,
    ) -> None:
        row = connection.execute(
            """
            SELECT provider, feed, adjustment, timeframe
            FROM historical_dataset_metadata
            WHERE id = 1
            """
        ).fetchone()
        if row is None:
            raise DatasetConfigurationError(
                "Historical dataset metadata is unknown; refusing to write candles."
            )
        stored = (
            row["provider"],
            row["feed"],
            row["adjustment"],
            row["timeframe"],
        )
        incoming = (
            configuration.provider,
            configuration.feed,
            configuration.adjustment,
            configuration.timeframe,
        )
        if stored != incoming:
            raise DatasetConfigurationError(
                "Historical data configuration does not match the dataset "
                "(provider, feed, adjustment, or timeframe mismatch); "
                "refusing to write candles."
            )
        if configuration.adjustment != HISTORICAL_PRICE_ADJUSTMENT:
            raise DatasetConfigurationError(
                "Historical writes must use the configured split adjustment."
            )

    def _upsert_prepared(
        self,
        connection: sqlite3.Connection,
        candles: Sequence[_PreparedCandle],
        source: str | None,
        recorded_at: str,
    ) -> UpsertSummary:
        inserted = updated = unchanged = 0
        for candle in candles:
            timestamp = _utc_isoformat(candle.timestamp)
            row = connection.execute(
                """
                SELECT open, high, low, close, volume, vwap, trade_count
                FROM historical_candles
                WHERE symbol = ? AND timestamp = ?
                """,
                (candle.symbol, timestamp),
            ).fetchone()
            new_values = dict(zip(CANDLE_VALUE_COLUMNS, candle.values))
            if row is None:
                connection.execute(
                    """
                    INSERT INTO historical_candles (
                        symbol, timestamp, open, high, low, close, volume, vwap,
                        trade_count, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        candle.symbol,
                        timestamp,
                        *candle.values,
                        recorded_at,
                        recorded_at,
                    ),
                )
                inserted += 1
                continue

            previous_values = {column: row[column] for column in CANDLE_VALUE_COLUMNS}
            if all(previous_values[column] == new_values[column] for column in CANDLE_VALUE_COLUMNS):
                unchanged += 1
                continue

            connection.execute(
                """
                UPDATE historical_candles
                SET open = ?, high = ?, low = ?, close = ?, volume = ?, vwap = ?,
                    trade_count = ?, updated_at = ?
                WHERE symbol = ? AND timestamp = ?
                """,
                (*candle.values, recorded_at, candle.symbol, timestamp),
            )
            connection.execute(
                """
                INSERT INTO candle_corrections (
                    symbol, candle_timestamp, previous_values, new_values,
                    detected_at, source
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    candle.symbol,
                    timestamp,
                    json.dumps(previous_values, sort_keys=True, separators=(",", ":")),
                    json.dumps(new_values, sort_keys=True, separators=(",", ":")),
                    recorded_at,
                    source,
                ),
            )
            updated += 1
        return UpsertSummary(inserted=inserted, updated=updated, unchanged=unchanged)


def _normalize_symbol(symbol: str) -> str:
    if not isinstance(symbol, str):
        raise DataIntegrityError("Symbol must be a string")
    normalized = symbol.strip().upper()
    if not SYMBOL_PATTERN.fullmatch(normalized):
        raise DataIntegrityError("Invalid symbol format")
    return normalized


def _prepare_candle(candle: DailyBar) -> _PreparedCandle:
    try:
        symbol = _normalize_symbol(candle.symbol)
        timestamp = candle.timestamp
        if not isinstance(timestamp, datetime) or timestamp.tzinfo is None:
            raise DataIntegrityError("Candle timestamp must be timezone-aware")
        if timestamp.utcoffset() is None:
            raise DataIntegrityError("Candle timestamp must be timezone-aware")
        timestamp = timestamp.astimezone(UTC)

        ohlcv: dict[str, float] = {}
        for name in ("open", "high", "low", "close", "volume"):
            raw_value = getattr(candle, name)
            if isinstance(raw_value, bool):
                raise DataIntegrityError(f"{name} must be a numeric value")
            value = float(raw_value)
            if not math.isfinite(value):
                raise DataIntegrityError(f"{name} must be finite")
            if name == "volume":
                if value < 0:
                    raise DataIntegrityError("volume must not be negative")
            elif value <= 0:
                raise DataIntegrityError(f"{name} must be positive")
            ohlcv[name] = value

        if (
            ohlcv["high"] < max(ohlcv["open"], ohlcv["low"], ohlcv["close"])
            or ohlcv["low"] > min(ohlcv["open"], ohlcv["high"], ohlcv["close"])
        ):
            raise DataIntegrityError("Candle high/low values are inconsistent")

        values: dict[str, float | int | None] = dict(ohlcv)
        vwap = candle.vwap
        if vwap is not None:
            if isinstance(vwap, bool):
                raise DataIntegrityError("vwap must be a numeric value")
            vwap = float(vwap)
            if not math.isfinite(vwap) or vwap <= 0:
                raise DataIntegrityError("vwap must be finite and positive")
        values["vwap"] = vwap

        trade_count = candle.trade_count
        if trade_count is not None:
            if isinstance(trade_count, bool) or not isinstance(trade_count, int) or trade_count < 0:
                raise DataIntegrityError("trade_count must be a non-negative integer or None")
        values["trade_count"] = trade_count
        return _PreparedCandle(
            symbol=symbol,
            timestamp=timestamp,
            values=tuple(values[name] for name in CANDLE_VALUE_COLUMNS),
        )
    except (AttributeError, TypeError, ValueError, OverflowError) as exc:
        if isinstance(exc, DataIntegrityError):
            raise
        raise DataIntegrityError("Invalid candle record") from exc


def _row_to_candle(row: sqlite3.Row) -> DailyBar:
    return DailyBar(
        symbol=row["symbol"],
        timestamp=_parse_utc(row["timestamp"]),
        open=row["open"],
        high=row["high"],
        low=row["low"],
        close=row["close"],
        volume=row["volume"],
        vwap=row["vwap"],
        trade_count=row["trade_count"],
    )


def _parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise StorageError("Stored timestamp is not timezone-aware")
    return parsed.astimezone(UTC)


def _json_dates(values: Sequence[date]) -> str:
    return json.dumps([value.isoformat() for value in values], separators=(",", ":"))


def _row_to_coverage(row: sqlite3.Row) -> CoverageRecord:
    return CoverageRecord(
        symbol=row["symbol"],
        requested_start=date.fromisoformat(row["requested_start"]),
        requested_end=date.fromisoformat(row["requested_end"]),
        status=RetrievalStatus(row["retrieval_status"]),
        completeness_established=bool(row["completeness_established"]),
        missing_sessions=tuple(date.fromisoformat(value) for value in json.loads(row["missing_sessions"])),
        unverified_leading_sessions=tuple(
            date.fromisoformat(value) for value in json.loads(row["unverified_leading_sessions"])
        ),
        unverified_trailing_sessions=tuple(
            date.fromisoformat(value) for value in json.loads(row["unverified_trailing_sessions"])
        ),
        unverified_sessions=tuple(
            date.fromisoformat(value) for value in json.loads(row["unverified_sessions"])
        ),
        issues=tuple(json.loads(row["validation_issues"])),
        coverage_notes=tuple(json.loads(row["coverage_notes"])),
        provider=row["provider"],
        recorded_at=_parse_utc(row["recorded_at"]),
        source_retrieved_at=_parse_utc(row["source_retrieved_at"]) if row["source_retrieved_at"] else None,
    )
