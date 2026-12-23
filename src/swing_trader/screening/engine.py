from __future__ import annotations

from datetime import datetime, timezone
from typing import Sequence

from swing_trader.fundamentals.calculations import (
    calculate_earnings_surprise_criterion,
    calculate_sec_criteria,
)
from swing_trader.fundamentals.models import (
    EarningsSurpriseObservation,
    FundamentalObservation,
    FundamentalScreenResult,
)


UTC = timezone.utc


class FundamentalScreeningEngine:
    """Evaluates the fundamental strategy without changing technical scores."""

    def evaluate(
        self,
        cik: str,
        symbol: str,
        observations: Sequence[FundamentalObservation],
        earnings_surprises: Sequence[EarningsSurpriseObservation],
        as_of: datetime,
        *,
        evaluated_at: datetime | None = None,
    ) -> FundamentalScreenResult:
        if as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("as_of must be timezone-aware")
        evaluation_time = evaluated_at or datetime.now(UTC)
        if evaluation_time.tzinfo is None or evaluation_time.utcoffset() is None:
            raise ValueError("evaluated_at must be timezone-aware")

        criteria = (
            *calculate_sec_criteria(observations, as_of),
            calculate_earnings_surprise_criterion(earnings_surprises, as_of),
        )
        return FundamentalScreenResult(
            cik=cik.strip().zfill(10),
            symbol=symbol.strip().upper(),
            as_of=as_of,
            evaluated_at=evaluation_time,
            criteria=criteria,
        )
