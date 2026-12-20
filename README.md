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
5. Set `ALPACA_DATA_FEED=iex` for standard IEX data or `sip` if your Alpaca subscription provides SIP data.

Credentials are read only from environment variables and a local `.env` file. Do not commit `.env`.

Verify connectivity from the virtual environment:

```bash
python -m swing_trader.data.alpaca_market_data
```

The verification requests only the latest quote for `AAPL`. It does not retrieve historical data or place trades.

## Project layout

- `src/swing_trader/config.py`: environment and application configuration
- `src/swing_trader/engine.py`: independent trading-engine entry point
- `src/swing_trader/dashboard/`: Streamlit dashboard
- `src/swing_trader/broker/`: broker integration boundary
- `src/swing_trader/data/`: market and fundamental data providers
- `src/swing_trader/screening/`: fundamental and technical screening
- `src/swing_trader/signals/`: relative strength, VCP, and technical scoring
- `src/swing_trader/risk/`: position sizing, stops, concentration, and circuit breakers
- `src/swing_trader/execution/`: order planning and reconciliation
- `src/swing_trader/backtest/`: historical validation
- `src/swing_trader/notifications/`: Telegram notifications and controls
- `src/swing_trader/storage/`: database persistence

