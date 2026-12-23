from __future__ import annotations

from datetime import datetime
from typing import Protocol

from swing_trader.fundamentals.models import EarningsSurpriseBatch, FundamentalScreenResult
from swing_trader.screening.engine import FundamentalScreeningEngine
from swing_trader.storage.repository import FundamentalRepository


class EarningsSurpriseProvider(Protocol):
    def get_earnings_surprises(
        self,
        symbol: str,
        *,
        limit: int = 4,
    ) -> EarningsSurpriseBatch: ...


class FundamentalScreeningService:
    """Loads point-in-time inputs, screens them, and persists the immutable result."""

    def __init__(
        self,
        repository: FundamentalRepository,
        *,
        earnings_provider: EarningsSurpriseProvider | None = None,
        engine: FundamentalScreeningEngine | None = None,
    ) -> None:
        self._repository = repository
        self._earnings_provider = earnings_provider
        self._engine = engine or FundamentalScreeningEngine()

    def refresh_earnings_surprises(self, symbol: str) -> EarningsSurpriseBatch:
        if self._earnings_provider is None:
            raise RuntimeError("No earnings-surprise provider is configured.")
        batch = self._earnings_provider.get_earnings_surprises(symbol, limit=4)
        self._repository.persist_earnings_surprise_batch(batch)
        return batch

    def screen_company(
        self,
        cik: str,
        symbol: str,
        as_of: datetime,
        *,
        evaluated_at: datetime | None = None,
    ) -> FundamentalScreenResult:
        observations = self._repository.get_observations(cik, as_of)
        earnings = self._repository.get_earnings_surprises(symbol, as_of, limit=4)
        result = self._engine.evaluate(
            cik,
            symbol,
            observations,
            earnings,
            as_of,
            evaluated_at=evaluated_at,
        )
        self._repository.persist_screen_result(result)
        return result

    def get_qualified_candidates(self, as_of: datetime) -> tuple[FundamentalScreenResult, ...]:
        return self._repository.get_qualified_candidates(as_of)
