"""Market and fundamental data providers."""

from importlib import import_module

__all__ = [
    "AlpacaMarketDataClient",
    "MarketDataAPIError",
    "MarketDataAuthenticationError",
    "MarketDataConfigurationError",
    "MarketDataConnectionError",
]


def __getattr__(name: str):
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    module = import_module(".alpaca_market_data", __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value
