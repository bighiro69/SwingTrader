"""Database persistence."""

from swing_trader.storage.repository import (
    AnalysisScanRepository,
    CoverageRecord,
    DatasetMetadata,
    EarningsSurpriseIngestSummary,
    FundamentalIngestSummary,
    FundamentalRepository,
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
from swing_trader.storage.fundamentals import (
    FundamentalStorageError,
    SQLiteFundamentalRepository,
)
from swing_trader.storage.analysis import (
    AnalysisScanStorageError,
    PersistedAnalysisScan,
    SQLiteAnalysisScanRepository,
)
from swing_trader.storage.market_regime import SQLiteMarketRegimeRepository
from swing_trader.storage.trader_intelligence import SQLiteTraderIntelligenceRepository

__all__ = [
    "AnalysisScanRepository",
    "AnalysisScanStorageError",
    "CoverageRecord",
    "DataIntegrityError",
    "DatasetConfigurationError",
    "DatasetMetadata",
    "EarningsSurpriseIngestSummary",
    "FundamentalIngestSummary",
    "FundamentalRepository",
    "FundamentalStorageError",
    "HistoricalCandleRepository",
    "SQLiteDatabase",
    "SQLiteAnalysisScanRepository",
    "SQLiteFundamentalRepository",
    "SQLiteHistoricalCandleRepository",
    "StorageConfigurationError",
    "StorageError",
    "PersistedAnalysisScan",
    "UpsertSummary",
    "SQLiteMarketRegimeRepository",
    "SQLiteTraderIntelligenceRepository",
]
