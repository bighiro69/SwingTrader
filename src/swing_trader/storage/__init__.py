"""Database persistence."""

from swing_trader.storage.repository import (
    CoverageRecord,
    DatasetMetadata,
    HistoricalCandleRepository,
    UpsertSummary,
)
from swing_trader.storage.sqlite import (
    DataIntegrityError,
    DatasetConfigurationError,
    SQLiteDatabase,
    SQLiteHistoricalCandleRepository,
    StorageConfigurationError,
    StorageError,
)

__all__ = [
    "CoverageRecord",
    "DataIntegrityError",
    "DatasetConfigurationError",
    "DatasetMetadata",
    "HistoricalCandleRepository",
    "SQLiteDatabase",
    "SQLiteHistoricalCandleRepository",
    "StorageConfigurationError",
    "StorageError",
    "UpsertSummary",
]
