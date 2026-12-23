from __future__ import annotations

from datetime import date
from typing import Any

from swing_trader.data.finnhub_calendar import FinnhubEarningsCalendarProvider
from swing_trader.data.sec_reference import SECReferenceDataProvider
from swing_trader.storage.provider_snapshots import ProviderSnapshot, SQLiteProviderSnapshotRepository
from swing_trader.universe.alpaca import AlpacaAssetUniverseProvider


class ForwardSnapshotCollector:
    """Capture current provider responses for future point-in-time research."""

    def __init__(self, repository: SQLiteProviderSnapshotRepository, *,
                 assets: AlpacaAssetUniverseProvider | None = None,
                 sec: SECReferenceDataProvider | None = None,
                 finnhub: FinnhubEarningsCalendarProvider | None = None):
        self.repository, self.assets, self.sec, self.finnhub = repository, assets, sec, finnhub

    def collect(self, *, calendar_start: date | None = None, calendar_end: date | None = None) -> tuple[ProviderSnapshot, ...]:
        results: list[ProviderSnapshot] = []
        if self.assets:
            batch = self.assets.get_assets()
            results.append(self.repository.persist("universe", "alpaca_assets", batch.retrieved_at,
                "CURRENT_FORWARD_SNAPSHOT", {"complete": batch.complete, "issues": batch.issues,
                    "assets": [vars(asset) for asset in batch.assets],
                    "limitations": ["current directory only; no historical or delisted membership"]}))
        if self.sec:
            batch = self.sec.get_current_ticker_map()
            results.append(self.repository.persist("ticker_cik_classification", "sec_edgar", batch.retrieved_at,
                "CURRENT_FORWARD_SNAPSHOT", {"complete": batch.complete, "issues": batch.issues,
                    "mappings": [vars(item) for item in batch.mappings],
                    "limitations": ["current ticker mapping and SIC descriptions only; no historical security class/industry timeline"]}))
        if self.finnhub and calendar_start and calendar_end:
            batch = self.finnhub.get_calendar(calendar_start, calendar_end)
            results.append(self.repository.persist("earnings_calendar", "finnhub", batch.retrieved_at,
                batch.coverage_scope, {"requested_start": batch.requested_start, "requested_end": batch.requested_end,
                    "complete": batch.complete, "issues": batch.issues,
                    "events": [vars(item) for item in batch.events],
                    "limitations": ["calendar snapshot retrieval time is known; original publication time is not"]}))
        return tuple(results)
