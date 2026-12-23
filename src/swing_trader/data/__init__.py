"""Market and fundamental data providers."""

from importlib import import_module

__all__ = [
    "AlpacaMarketDataClient",
    "DailyBar",
    "FinnhubAPIError",
    "FinnhubConfigurationError",
    "FinnhubConnectionError",
    "FinnhubEarningsProvider",
    "FinnhubProviderError",
    "FinnhubResponseError",
    "HistoricalDataConfiguration",
    "HistoricalBarsResult",
    "MarketDataAPIError",
    "MarketDataAuthenticationError",
    "MarketDataConfigurationError",
    "MarketDataConnectionError",
    "RetrievalStatus",
    "SECAPIError",
    "SECConfigurationError",
    "SECConnectionError",
    "SECEDGARClient",
    "SECProviderError",
    "SECResponseError",
    "SymbolBarsResult",
]


def __getattr__(name: str):
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    module_name = (
        ".historical_bars"
        if name
        in {
            "DailyBar",
            "HistoricalDataConfiguration",
            "HistoricalBarsResult",
            "RetrievalStatus",
            "SymbolBarsResult",
        }
        else ".finnhub_earnings"
        if name
        in {
            "FinnhubAPIError",
            "FinnhubConfigurationError",
            "FinnhubConnectionError",
            "FinnhubEarningsProvider",
            "FinnhubProviderError",
            "FinnhubResponseError",
        }
        else ".sec_edgar"
        if name
        in {
            "SECAPIError",
            "SECConfigurationError",
            "SECConnectionError",
            "SECEDGARClient",
            "SECProviderError",
            "SECResponseError",
        }
        else ".alpaca_market_data"
    )
    module = import_module(module_name, __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value
