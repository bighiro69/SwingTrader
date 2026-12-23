from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Protocol, Sequence

from swing_trader.data.historical_bars import (
    DailyBar,
    HistoricalDataConfiguration,
    HistoricalBarsResult,
    RetrievalStatus,
)
from swing_trader.fundamentals.models import (
    EarningsSurpriseBatch,
    EarningsSurpriseObservation,
    FundamentalScreenResult,
    FundamentalDataIssue,
    FundamentalFiling,
    FundamentalObservation,
    FundamentalPayload,
    SECCompanyData,
)

if TYPE_CHECKING:
    from swing_trader.analysis.models import AnalysisScanResult
    from swing_trader.storage.analysis import PersistedAnalysisScan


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
    source_retrieved_at: datetime | None = None


@dataclass(frozen=True)
class DatasetMetadata:
    provider: str
    feed: str
    adjustment: str
    timeframe: str
    initialized_at: datetime


@dataclass(frozen=True)
class FundamentalIngestSummary:
    inserted_payloads: int = 0
    existing_payloads: int = 0
    inserted_filings: int = 0
    existing_filings: int = 0
    inserted_observations: int = 0
    existing_observations: int = 0
    inserted_issues: int = 0
    existing_issues: int = 0


@dataclass(frozen=True)
class EarningsSurpriseIngestSummary:
    inserted_payloads: int = 0
    existing_payloads: int = 0
    inserted_observations: int = 0
    existing_observations: int = 0
    inserted_issues: int = 0
    existing_issues: int = 0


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


class FundamentalRepository(Protocol):
    """Append-only persistence contract for point-in-time fundamental data."""

    def persist_company_data(
        self,
        company_data: SECCompanyData,
    ) -> FundamentalIngestSummary: ...

    def get_filings(
        self,
        cik: str,
        as_of: datetime,
    ) -> tuple[FundamentalFiling, ...]: ...

    def get_observations(
        self,
        cik: str,
        as_of: datetime,
        *,
        metric: str | None = None,
    ) -> tuple[FundamentalObservation, ...]: ...

    def get_payloads(self, cik: str) -> tuple[FundamentalPayload, ...]: ...

    def get_issues(self, cik: str) -> tuple[FundamentalDataIssue, ...]: ...

    def persist_earnings_surprise_batch(
        self,
        batch: EarningsSurpriseBatch,
    ) -> EarningsSurpriseIngestSummary: ...

    def get_earnings_surprises(
        self,
        symbol: str,
        as_of: datetime,
        *,
        limit: int = 4,
    ) -> tuple[EarningsSurpriseObservation, ...]: ...

    def persist_screen_result(self, result: FundamentalScreenResult) -> None: ...

    def get_screen_result(
        self,
        cik: str,
        as_of: datetime,
    ) -> FundamentalScreenResult | None: ...

    def get_qualified_candidates(
        self,
        as_of: datetime,
    ) -> tuple[FundamentalScreenResult, ...]: ...


class AnalysisScanRepository(Protocol):
    """Append-only persistence contract for reproducible stock-analysis scans."""

    def persist_scan(self, result: AnalysisScanResult) -> None: ...

    def get_scan(self, scan_id: str) -> PersistedAnalysisScan | None: ...

    def get_latest_scan(
        self,
        as_of: datetime | None = None,
    ) -> PersistedAnalysisScan | None: ...
