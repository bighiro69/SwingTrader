from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Protocol, Sequence

from swing_trader.fundamentals.models import CriterionStatus


class MarketCapCategory(StrEnum):
    SMALL = "small"
    MID = "mid"
    LARGE = "large"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class UniverseRules:
    min_share_price: Decimal = Decimal("5")
    min_average_daily_dollar_volume: Decimal = Decimal("10000000")
    dollar_volume_window: int = 50
    allowed_exchanges: frozenset[str] = frozenset({"NYSE", "NASDAQ"})

    def __post_init__(self) -> None:
        if self.min_share_price <= 0:
            raise ValueError("min_share_price must be positive")
        if self.min_average_daily_dollar_volume <= 0:
            raise ValueError("minimum average dollar volume must be positive")
        if self.dollar_volume_window < 1:
            raise ValueError("dollar_volume_window must be positive")
        normalized = frozenset(item.strip().upper() for item in self.allowed_exchanges)
        if not normalized or not normalized <= {"NYSE", "NASDAQ"}:
            raise ValueError("allowed_exchanges must contain NYSE and/or NASDAQ")
        object.__setattr__(self, "allowed_exchanges", normalized)


@dataclass(frozen=True)
class AlpacaAssetRecord:
    symbol: str
    name: str
    exchange: str | None
    asset_class: str | None
    status: str | None
    tradable: bool | None
    retrieved_at: datetime
    provider: str = "alpaca_assets"

    def __post_init__(self) -> None:
        if not self.symbol.strip():
            raise ValueError("asset symbol must not be empty")
        if self.retrieved_at.tzinfo is None or self.retrieved_at.utcoffset() is None:
            raise ValueError("retrieved_at must be timezone-aware")


@dataclass(frozen=True)
class UniverseAssetBatch:
    assets: tuple[AlpacaAssetRecord, ...]
    retrieved_at: datetime
    complete: bool
    issues: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.retrieved_at.tzinfo is None or self.retrieved_at.utcoffset() is None:
            raise ValueError("asset batch retrieved_at must be timezone-aware")


@dataclass(frozen=True)
class SecurityClassification:
    symbol: str
    individual_stock: bool | None
    is_etf: bool | None
    is_otc: bool | None
    is_leveraged: bool | None
    industry: str | None
    market_cap_category: MarketCapCategory = MarketCapCategory.UNKNOWN
    market_cap: Decimal | None = None
    provider: str | None = None
    source_id: str | None = None
    available_at: datetime | None = None

    def __post_init__(self) -> None:
        if not self.symbol.strip():
            raise ValueError("classification symbol must not be empty")
        if self.market_cap is not None and (
            not self.market_cap.is_finite() or self.market_cap < 0
        ):
            raise ValueError("market_cap must be a finite nonnegative value")
        if self.available_at is not None and (
            self.available_at.tzinfo is None or self.available_at.utcoffset() is None
        ):
            raise ValueError("classification available_at must be timezone-aware")
        if self.market_cap is not None and self.market_cap_category is MarketCapCategory.UNKNOWN:
            raise ValueError("known market cap must include a market_cap_category")
        if self.market_cap_category is not MarketCapCategory.UNKNOWN and self.market_cap is None:
            raise ValueError("market_cap_category requires a market_cap value")

    @property
    def verified(self) -> bool:
        return (
            self.individual_stock is True
            and self.is_etf is False
            and self.is_otc is False
            and self.is_leveraged is False
            and bool(self.provider)
            and bool(self.source_id)
            and self.available_at is not None
        )


@dataclass(frozen=True)
class UniverseCheck:
    name: str
    status: CriterionStatus
    value: str | Decimal | bool | None
    threshold: str | Decimal | bool | None
    explanation: str


@dataclass(frozen=True)
class UniverseEligibility:
    symbol: str
    status: CriterionStatus
    checks: tuple[UniverseCheck, ...]
    market_cap_category: MarketCapCategory
    industry: str | None
    classification_provider: str | None
    classification_source_id: str | None
    explanation: str

    @property
    def eligible(self) -> bool:
        return self.status is CriterionStatus.PASS


class UniverseAssetProvider(Protocol):
    def get_assets(self) -> UniverseAssetBatch: ...


class SecurityClassificationProvider(Protocol):
    def get_classifications(
        self,
        symbols: Sequence[str],
        as_of: datetime,
    ) -> dict[str, SecurityClassification]: ...
