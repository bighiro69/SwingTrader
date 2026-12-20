from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol, Sequence

from swing_trader.data.historical_bars import (
    DailyBar,
    HistoricalDataConfiguration,
    HistoricalBarsResult,
    RetrievalStatus,
)


@dataclass(frozen=True)
class UpsertSummary:
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0


@dataclass(frozen=True)
class CoverageRecord:
    symbol: str
    requested_start: date
    requested_end: date
    status: RetrievalStatus
    completeness_established: bool
    missing_sessions: tuple[date, ...]
    unverified_leading_sessions: tuple[date, ...]
    unverified_trailing_sessions: tuple[date, ...]
    unverified_sessions: tuple[date, ...]
    issues: tuple[str, ...]
    coverage_notes: tuple[str, ...]
    provider: str | None
    recorded_at: datetime


@dataclass(frozen=True)
class DatasetMetadata:
    provider: str
    feed: str
    adjustment: str
    timeframe: str
    initialized_at: datetime


class HistoricalCandleRepository(Protocol):
    """Storage contract for historical candles, independent of the DB backend."""

    def upsert_many(
        self,
        candles: Sequence[DailyBar],
        *,
        configuration: HistoricalDataConfiguration,
        source: str | None = None,
    ) -> UpsertSummary: ...

    def persist_historical_result(
        self,
        result: HistoricalBarsResult,
        requested_start: date,
        requested_end: date,
        *,
        source: str | None = None,
    ) -> UpsertSummary: ...

    def get_candles(
        self,
        symbols: str | Sequence[str],
        start: date | None = None,
        end: date | None = None,
    ) -> tuple[DailyBar, ...]: ...

    def get_latest_candle(self, symbol: str) -> DailyBar | None: ...

    def get_unstored_sessions(
        self,
        symbol: str,
        start: date,
        end: date,
    ) -> tuple[date, ...]: ...

    def get_coverage_records(self, symbol: str) -> tuple[CoverageRecord, ...]: ...

    def get_dataset_metadata(self) -> DatasetMetadata | None: ...
