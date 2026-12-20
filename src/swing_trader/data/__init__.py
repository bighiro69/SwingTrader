"""Market and fundamental data providers."""

from importlib import import_module

__all__ = [
    "AlpacaMarketDataClient",
    "DailyBar",
    "HistoricalDataConfiguration",
    "HistoricalBarsResult",
    "MarketDataAPIError",
    "MarketDataAuthenticationError",
    "MarketDataConfigurationError",
    "MarketDataConnectionError",
    "RetrievalStatus",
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
        else ".alpaca_market_data"
    )
    module = import_module(module_name, __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value
