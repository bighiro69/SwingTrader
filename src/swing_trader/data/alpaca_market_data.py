import logging
from datetime import date, timedelta
from typing import Sequence

from alpaca.common.exceptions import APIError
from alpaca.data import StockHistoricalDataClient
from alpaca.data.enums import DataFeed
from alpaca.data.requests import StockLatestQuoteRequest

from swing_trader.config import Settings, get_settings
from swing_trader.data.historical_bars import (
    DEFAULT_SYMBOL_BATCH_SIZE,
    HistoricalBarsResult,
    HistoricalBarsRetriever,
)
from swing_trader.data.rate_limit import shared_provider_limiter


logger = logging.getLogger(__name__)


class MarketDataConfigurationError(RuntimeError):
    """Required market-data configuration is missing or invalid."""


class MarketDataAuthenticationError(RuntimeError):
    """Alpaca rejected the market-data credentials."""


class MarketDataConnectionError(RuntimeError):
    """Alpaca market data could not be reached."""


class MarketDataAPIError(RuntimeError):
    """Alpaca market-data API returned an error."""


class AlpacaMarketDataClient:
    """Read-only connectivity boundary for the Alpaca market-data API."""

    def __init__(
        self,
        settings: Settings | None = None,
        client: StockHistoricalDataClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._validate_configuration()
        self._client = client or StockHistoricalDataClient(
            api_key=self.settings.alpaca_api_key,
            secret_key=self.settings.alpaca_api_secret,
        )

    def _validate_configuration(self) -> None:
        missing = [
            name
            for name, value in (
                ("ALPACA_API_KEY", self.settings.alpaca_api_key),
                ("ALPACA_API_SECRET", self.settings.alpaca_api_secret),
            )
            if not value
        ]
        if missing:
            raise MarketDataConfigurationError(
                "Missing required market-data configuration: " + ", ".join(missing)
            )

        try:
            self.feed = DataFeed(self.settings.alpaca_data_feed)
        except ValueError as exc:
            raise MarketDataConfigurationError(
                "ALPACA_DATA_FEED must be a supported Alpaca market-data feed"
            ) from exc

    def check_connection(self, symbol: str = "AAPL") -> bool:
        """Verify credentials and market-data access using a latest quote request."""
        symbol = symbol.strip().upper()
        if not symbol:
            raise MarketDataConfigurationError("The connectivity symbol must not be empty")

        try:
            request = StockLatestQuoteRequest(symbol_or_symbols=symbol, feed=self.feed)
            result = self._client.get_stock_latest_quote(request)
        except APIError as exc:
            status_code = exc.status_code
            if status_code in (401, 403):
                logger.error("Alpaca market-data authentication failed")
                raise MarketDataAuthenticationError(
                    "Alpaca market-data authentication failed"
                ) from exc

            logger.error("Alpaca market-data API returned an error")
            raise MarketDataAPIError("Alpaca market-data API returned an error") from exc
        except Exception as exc:
            logger.error("Could not connect to Alpaca market data")
            raise MarketDataConnectionError(
                "Could not connect to Alpaca market data"
            ) from exc

        if not result:
            logger.error("Alpaca market-data probe returned no quote")
            raise MarketDataAPIError("Alpaca market-data probe returned no quote")

        logger.info("Alpaca market-data connectivity check succeeded")
        return True

    def get_daily_bars(
        self,
        symbols: str | Sequence[str],
        start: date,
        end: date,
        *,
        batch_size: int = DEFAULT_SYMBOL_BATCH_SIZE,
    ) -> HistoricalBarsResult:
        """Retrieve and validate completed daily OHLCV bars for one or more symbols."""
        retriever = HistoricalBarsRetriever(
            client=self._client,
            feed=self.feed,
            batch_size=batch_size,
            availability_delay=timedelta(
                minutes=self.settings.alpaca_sip_delay_minutes if self.feed.value == "sip" else 0
            ),
            rate_limiter=shared_provider_limiter("alpaca_historical", self.settings.alpaca_requests_per_minute),
        )
        return retriever.retrieve(symbols=symbols, start=start, end=end)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    try:
        AlpacaMarketDataClient().check_connection()
        print("Alpaca market-data connection successful.")
    except (
        MarketDataConfigurationError,
        MarketDataAuthenticationError,
        MarketDataConnectionError,
        MarketDataAPIError,
    ) as exc:
        print(f"Alpaca market-data connection failed: {exc}")
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
