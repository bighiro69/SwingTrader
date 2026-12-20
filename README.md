# SwingTrader

An educational, modular Python platform for SEPA-style swing trading.

The initial goal is a **paper-trading-only** system. Live trading is not implemented or enabled.

## Development setup

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
cp .env.example .env
pytest
```

## Alpaca market-data configuration

1. Create an Alpaca account and obtain API credentials for paper trading.
2. Copy `.env.example` to `.env`.
3. Set `ALPACA_API_KEY` and `ALPACA_API_SECRET`.
4. Keep `ALPACA_PAPER=true`. The market-data client is read-only and does not submit orders.
5. Set `ALPACA_DATA_FEED=iex` for IEX-only data or `sip` if your Alpaca account has SIP entitlement. SIP access may require an eligible subscription. IEX data is exchange-specific, not consolidated US-market coverage. Feed permission and symbol coverage depend on the Alpaca account and plan.

Credentials are read only from environment variables and a local `.env` file. Do not commit `.env`.

Verify connectivity from the virtual environment:

```bash
python -m swing_trader.data.alpaca_market_data
```

The verification requests only the latest quote for `AAPL`. It does not retrieve historical data or place trades.

## Historical daily bars

Use the same read-only Alpaca market-data client to request one symbol or a list of symbols:

```python
from datetime import date
from swing_trader.data import AlpacaMarketDataClient

client = AlpacaMarketDataClient()
result = client.get_daily_bars(
    ["AAPL", "MSFT", "NVDA"],
    start=date(2024, 1, 1),
    end=date(2024, 3, 31),
)

print(result.status)
for symbol, symbol_result in result.symbols.items():
    print(symbol, symbol_result.status, len(symbol_result.bars), symbol_result.issues)
    print(symbol_result.completeness_established, symbol_result.coverage_notes)
```

Date bounds are inclusive. Large requests are split into batches of up to 100 symbols by default; pass `batch_size` from 1 to 100 to use smaller batches. Returned `DailyBar` records have UTC-aware timestamps and OHLCV values, with VWAP and trade count when available. Per-symbol results identify invalid data; overall results distinguish retrieval success, partial success, and failure.

Expected sessions use the XNYS calendar, so weekends, holidays, early closes, and an in-progress current session are handled without fabricating candles. `missing_sessions` contains only gaps strictly between returned bars. Sessions before the first returned bar and after the last returned bar are listed separately as `unverified_leading_sessions` and `unverified_trailing_sessions`; when no bars are returned, expected sessions are listed as `unverified_sessions`. `completeness_established` remains false because the project does not have a reliable listing-history source. Unverified edge dates are not treated as missing, and a successful retrieval status does not certify complete historical coverage.

The SDK paginates bar responses, and the client batches up to 100 symbols and stops sending later batches after a rate-limit response. However, the mock test suite does not verify actual Alpaca multi-symbol limits, server pagination, rate-limit behavior, feed permissions, or real endpoint behavior. Verify those with valid Alpaca credentials and the selected feed before relying on broad retrievals.

Historical requests explicitly use Alpaca's `split` adjustment; the policy is centralized as `HISTORICAL_PRICE_ADJUSTMENT` in `src/swing_trader/config.py`, not taken from Alpaca's API default. Split adjustment accounts for stock splits in prices and volume. Dividend adjustments are excluded initially so price history is not dividend-adjusted; these results are therefore **not dividend-inclusive total returns**. Alpaca may revise previously returned values as corporate-action information changes.

## SQLite historical-data storage

`DATABASE_URL` configures the local SQLite file. The default is `sqlite:///swing_trader.db`, resolved relative to the project root; absolute file paths can also use the `sqlite:////absolute/path/database.sqlite` form. The parent directory is created when the repository initializes. SQLite memory URLs and other database URL schemes are not supported by this initial backend.

```python
from datetime import date
from swing_trader.data import AlpacaMarketDataClient
from swing_trader.storage import SQLiteDatabase, SQLiteHistoricalCandleRepository

market_data = AlpacaMarketDataClient()
result = market_data.get_daily_bars(["AAPL", "MSFT"], date(2024, 1, 1), date(2024, 1, 31))
repository = SQLiteHistoricalCandleRepository(SQLiteDatabase())
repository.persist_historical_result(result, date(2024, 1, 1), date(2024, 1, 31), source="alpaca")
```

The storage repository persists candles, correction audit entries, and Stage 3 coverage/validation metadata separately from market-data retrieval. It also records the provider, feed, adjustment basis, daily timeframe, and dataset initialization time. Incoming retrieval configuration must match this metadata before candles are written. A populated legacy database without metadata is treated as `unknown`; initialization does not label or rewrite its existing candles, and ingestion and technical-indicator calculations are rejected until the dataset is handled explicitly. `missing_sessions` remains distinct from unverified edge sessions; no coverage is marked complete without a listing-history source. `get_unstored_sessions` returns exchange sessions without locally stored candles as retrieval candidates, not proof that data is missing for a listed stock.

## Technical indicators

The indicator engine reads candles through the historical-candle repository and does not retrieve market data or persist derived values:

```python
from datetime import date
from swing_trader.indicators import TechnicalIndicatorEngine
from swing_trader.storage import SQLiteDatabase, SQLiteHistoricalCandleRepository

repository = SQLiteHistoricalCandleRepository(SQLiteDatabase())
engine = TechnicalIndicatorEngine(repository, benchmark_symbol="SPY")
result = engine.calculate(["AAPL", "MSFT"], as_of=date(2024, 12, 31))
indicators = result.results["AAPL"]
print(indicators.sma[50], indicators.atr_14, indicators.relative_performance)
```

All windows use XNYS trading sessions: SMAs and average volume/dollar volume use their full 10/20/50/150/200 or 50-session observations; 52-week extrema use 252 sessions; 3/6/12-month returns use 63/126/252 sessions. Returns use endpoint closes, require exact shared stock/benchmark endpoint dates, and are not filled across missing observations. A rolling SMA, ATR, volume average, or 52-week value is unavailable if any required session is missing. ATR is the arithmetic mean of 14 True Ranges, requiring 15 consecutive observations; True Range is the maximum of high-low, absolute high-previous-close, and absolute low-previous-close. Average dollar volume uses close × volume.

The default relative-performance benchmark is the configurable `SPY` symbol as an S&P 500 proxy. Weighted relative performance is the weighted sum of stock-minus-benchmark percentage returns (50% 3-month, 30% 6-month, 20% 12-month); no percentile ranking is calculated. `as_of` is an inclusive calendar date, future observations are filtered, and only completed XNYS sessions are used. Missing interior sessions, unverified leading/trailing sessions, and ingestion validation notes are exposed in each result's `data_quality`; insufficient calculations carry an explicit reason.

`price_basis` is `split_adjusted`. Alpaca's split adjustment is requested explicitly; dividend adjustment is excluded initially, so indicators and returns are not dividend-inclusive total returns. Corporate-action information can change previously returned historical values; the storage correction audit records changed candle values. Historical indicator calculations do not use observations after their effective `as_of` date. Derived values are intentionally not stored; this avoids stale indicators when candle corrections are upserted.

## Project layout

- `src/swing_trader/config.py`: environment and application configuration
- `src/swing_trader/engine.py`: independent trading-engine entry point
- `src/swing_trader/dashboard/`: Streamlit dashboard
- `src/swing_trader/broker/`: broker integration boundary
- `src/swing_trader/data/`: market and fundamental data providers
- `src/swing_trader/indicators/`: technical indicator calculations
- `src/swing_trader/screening/`: fundamental and technical screening
- `src/swing_trader/signals/`: relative strength, VCP, and technical scoring
- `src/swing_trader/risk/`: position sizing, stops, concentration, and circuit breakers
- `src/swing_trader/execution/`: order planning and reconciliation
- `src/swing_trader/backtest/`: historical validation
- `src/swing_trader/notifications/`: Telegram notifications and controls
- `src/swing_trader/storage/`: database persistence

