from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Protocol

from alpaca.common.exceptions import APIError
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import AssetClass, AssetStatus
from alpaca.trading.requests import GetAssetsRequest

from swing_trader.config import Settings, get_settings
from swing_trader.universe.models import AlpacaAssetRecord, UniverseAssetBatch


logger = logging.getLogger(__name__)
UTC = timezone.utc


class AssetListingClient(Protocol):
    def get_all_assets(self, filter: GetAssetsRequest | None = None): ...


class UniverseProviderError(RuntimeError):
    """The Alpaca asset directory could not be retrieved safely."""


class AlpacaAssetUniverseProvider:
    """Read-only reader for Alpaca's active US-equity asset directory."""

    def __init__(
        self,
        settings: Settings | None = None,
        client: AssetListingClient | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        if client is None:
            missing = [
                name
                for name, value in (
                    ("ALPACA_API_KEY", self._settings.alpaca_api_key),
                    ("ALPACA_API_SECRET", self._settings.alpaca_api_secret),
                )
                if not value
            ]
            if missing:
                raise UniverseProviderError(
                    "Missing Alpaca asset-directory configuration: "
                    + ", ".join(missing)
                )
            # This client only reads the asset directory; it exposes no order operations.
            client = TradingClient(
                self._settings.alpaca_api_key,
                self._settings.alpaca_api_secret,
                paper=True,
            )
        self._client = client

    def get_assets(self) -> UniverseAssetBatch:
        try:
            response = self._client.get_all_assets(
                GetAssetsRequest(
                    status=AssetStatus.ACTIVE,
                    asset_class=AssetClass.US_EQUITY,
                )
            )
        except APIError as exc:
            logger.error("Alpaca asset-directory request failed (HTTP %s)", exc.status_code)
            raise UniverseProviderError(
                f"Alpaca asset-directory request failed with HTTP {exc.status_code}."
            ) from exc
        except Exception as exc:
            logger.error("Alpaca asset-directory connection failed")
            raise UniverseProviderError(
                f"Alpaca asset-directory request failed ({type(exc).__name__})."
            ) from exc

        retrieved_at = datetime.now(UTC)
        if not isinstance(response, list):
            raise UniverseProviderError(
                "Alpaca asset-directory response was not a list."
            )
        assets: list[AlpacaAssetRecord] = []
        issues: list[str] = []
        for index, asset in enumerate(response):
            symbol = getattr(asset, "symbol", None)
            if not isinstance(symbol, str) or not symbol.strip():
                issues.append(f"Skipped asset row {index}: symbol is missing.")
                continue
            assets.append(
                AlpacaAssetRecord(
                    symbol=symbol.strip().upper(),
                    name=_text(getattr(asset, "name", None)) or "",
                    exchange=_enum_text(getattr(asset, "exchange", None)),
                    asset_class=_enum_text(getattr(asset, "asset_class", None)),
                    status=_enum_text(getattr(asset, "status", None)),
                    tradable=_optional_bool(getattr(asset, "tradable", None)),
                    retrieved_at=retrieved_at,
                )
            )
        return UniverseAssetBatch(
            assets=tuple(assets),
            retrieved_at=retrieved_at,
            complete=not issues,
            issues=tuple(issues),
        )


def _text(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _enum_text(value: object) -> str | None:
    if value is None:
        return None
    raw = getattr(value, "value", value)
    return _text(raw)


def _optional_bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None
