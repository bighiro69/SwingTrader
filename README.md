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
5. Set `ALPACA_DATA_FEED=iex` for IEX-only data or `sip` for consolidated SIP history. Alpaca's FAQ permits historical SIP requests on an unsubscribed account when the query end is at least 15 minutes old; this repository's existing account passed a bounded explicit SIP read. Realtime/latest access has separate plan limits. IEX remains exchange-specific and is never presented as consolidated volume.

Credentials are read only from environment variables and a local `.env` file. Do not commit `.env`.

Verify connectivity from the virtual environment:

```bash
python -m swing_trader.data.alpaca_market_data
```

The verification requests only the latest quote for `AAPL`. It does not retrieve historical data or place trades.

## Fundamental data and screening

The read-only SEC EDGAR adapter uses `SEC_USER_AGENT` to identify the application and a real contact email; configure it in `.env` before making SEC requests. It fetches company submissions (including advertised archive shards) and Company Facts, retains the raw JSON responses, and exposes provenance-rich filing and US-GAAP observation records. An example use is:

```python
from swing_trader.data import SECEDGARClient
from swing_trader.storage import SQLiteDatabase, SQLiteFundamentalRepository

sec = SECEDGARClient()
company_data = sec.get_company_data("320193")  # Apple CIK
fundamentals = SQLiteFundamentalRepository(SQLiteDatabase())
summary = fundamentals.persist_company_data(company_data)
```

SEC requests use `certifi`'s CA bundle with TLS certificate and hostname verification enabled. SEC filings and observations are append-only and queryable by an aware UTC `as_of` timestamp. SEC acceptance timestamps are used only when aligned with their filing rows; absent or misaligned timestamps use the next XNYS session open after the filing date. Each response has its own UTC retrieval timestamp. Missing archive metadata, skipped required filing rows, or facts without a matching filing are reported as partial retrievals; valid partial records remain available for inspection, but incomplete bundles cannot be persisted. The repository checks each observation against its persisted filing accession and availability metadata. Only a small explicit set of standard US-GAAP tags is normalized. Unsupported units, malformed facts, and basic EPS are retained as issues or indeterminate observations rather than silently substituted for GAAP diluted EPS.

The screening engine evaluates quarterly diluted GAAP EPS growth (>=25%), quarterly revenue growth (>=20%), completed fiscal-year diluted GAAP EPS growth (>=25%), ROE (>=17%), EPS-growth acceleration, two consecutive quarters of positive EPS and revenue growth, and at least three verified earnings-surprise beats among the latest four quarters. Each criterion independently returns `PASS`, `FAIL`, or `INDETERMINATE`; a company qualifies only when every criterion passes. Missing, incompatible, ambiguous, or not-yet-public data cannot pass. Quarterly EPS uses directly reported quarter-duration facts only; quarterly revenue may be derived from adjacent YTD values with matching concept and unit. Annual EPS is never constructed by subtracting YTD EPS.

Use the provider adapter and service separately from technical scoring:

```python
from datetime import datetime, timezone
from decimal import Decimal

from swing_trader.data import FinnhubEarningsProvider, SECEDGARClient
from swing_trader.screening import FundamentalScreeningService
from swing_trader.storage import SQLiteDatabase, SQLiteFundamentalRepository

repository = SQLiteFundamentalRepository(SQLiteDatabase())
sec_data = SECEDGARClient().get_company_data("0000789019")
repository.persist_company_data(sec_data)
screening = FundamentalScreeningService(
    repository,
    earnings_provider=FinnhubEarningsProvider(),
)
screening.refresh_earnings_surprises("MSFT")
result = screening.screen_company(
    "0000789019",
    "MSFT",
    datetime.now(timezone.utc),
)
print(result.qualifies, result.criteria)
```

Set `FINNHUB_API_KEY` in the project-root `.env` to retrieve earnings surprises. The Finnhub `/stock/earnings` response used by this adapter does not identify GAAP diluted versus non-GAAP EPS or provide a public release timestamp. Those records are retained with provenance but marked indeterminate and are not counted as beats; the adapter does not claim historical point-in-time accuracy. Screening therefore remains fail-closed until surprise data with a verified basis and public-availability time is available. The Finnhub endpoint implementation is mock-tested; live Finnhub access has not been verified.

Calculation and screen results are persisted append-only. A screen query uses both its `as_of` data cutoff and evaluation timestamp; later amendments and retrievals cannot be included in an earlier as-of result. `get_qualified_candidates(as_of)` returns only the latest eligible passing result for each company, for future scanner integration. The current SEC adapter supports standard US-GAAP concepts only, and the project does not provide a ticker-to-CIK history service.

A changed fact under the same accession and reporting context is rejected transactionally; it is not assigned the original filing's availability timestamp. New amendment accessions are retained separately.

Automated tests mock SEC responses and do not verify live EDGAR access. SEC requires an identifying User-Agent and applies fair-access controls; verify the current API behavior and request policy before large-scale use.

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

## Market regime and permitted risk

`MarketRegimeEngine` evaluates caller-supplied, provenance-rich SPX and NDX daily index conditions, breadth (% eligible stocks above the 50-day average), and VIX as of an aware timestamp. The caller must provide completed daily-candle-derived index values; the engine does not make provider requests. Inputs after `as_of` or older than `max_input_age` are rejected. Missing breadth and VIX are explicit and make the result indeterminate. VIX is reported as normal (<20), elevated (20–30), or high (>30), and never by itself sets the regime.

Risk defaults are 0.50% for favorable, 0.25% for cautious, and 0% for unfavorable. Favorable requires both index trends positive and price above SMA50 above SMA200, plus strong breadth (>60%). Weak breadth (<40%), mixed indices, and elevated/high VIX are reported and lead to cautious risk when data and policy are complete. Either index matching an explicit unfavorable policy condition sets UNFAVORABLE. Indeterminate assessments permit 0%.

The slope lookbacks default to 10 sessions for SMA50 and 20 sessions for SMA200; these are provisional, unvalidated strategy parameters. Assessment records can be stored append-only with `SQLiteMarketRegimeRepository`. Historical vendor revisions are not preserved by the current candle store, so this does not provide full point-in-time history.

## Trade construction and portfolio risk (initial deterministic core)

`TradeProposalService` accepts supplied completed-candle entry evidence, an existing market regime assessment, and a timestamped account/portfolio snapshot. It never contacts a broker. It supports BREAKOUT and PULLBACK labels, applies a 5%/2% extension cap, requires volume at least 20% above 50-day average for confirmation, derives a stop below supplied structure by 0.5 ATR, then sizes whole shares against permitted risk and buying power. Targets use 2R and 3R from the original stop distance, allocating thirds with the remainder intended for future trailing management. Proposals are explicitly hypothetical.

Example: with $10,000 equity and favorable 0.50% risk, the initial risk budget is $50. If the entry is $101, structure low is $98, ATR14 is $2, and costs/slippage total $0.05 per share, effective risk is $4.05/share, so sizing is 12 whole shares ($48.60 planned risk), subject to buying power and all gates. Planned risk is not a guaranteed loss cap; gaps, slippage, and execution failures can produce greater losses.

EntrySignalEngine derives prior-resistance breakouts and support recoveries from completed candles, using causal swing lows. EarningsCalendar evaluates supplied verified dates over XNYS sessions. PortfolioRiskEngine applies the eight-position/two-per-industry limits and daily/drawdown latches; SQLitePortfolioRiskState preserves latches over restart. Aggregate risk/exposure thresholds remain explicit policy inputs; absent values produce a blocking incomplete-policy event. No broker calls or cancellations occur.

Support proximity (1.5%), pullback volume contraction (<=0.8x average), recovery volume (>=1.0x), and 2-left/2-right swing definition are provisional and unvalidated. Breakout confirmation uses >=1.2x volume (moderate); >=1.4x is strong. Earnings timing uncertainty blocks entry. No actual liquidations occur.

## Position management

`PositionManager` builds a pending position from an actionable hypothetical proposal and applies supplied, uniquely identified fills. Actual initial risk is finalized only when the planned entry quantity is fully filled or the caller explicitly marks entry completion; partial fills before then have no finalized actual-risk R basis. Once finalized, 1R uses weighted average confirmed entry minus the original stop, multiplied by filled entry quantity. Moving a stop does not redefine 1R. Fill costs are accumulated once and deducted from realized net P&L; gross realized P&L is based on filled exit quantity and weighted entry. Unrealized P&L uses remaining quantity.

Target methods produce intentions, not fills. Protective stop checks produce stop-market intentions and note gap risk. Stop tightening requires reliable supplied evidence and cannot loosen the stop. `SQLitePositionRepository` keeps event records and a checked latest snapshot for restart recovery. Historical replay can feed candle and fill events chronologically; when a candle can reach both stop and target, callers must retain both intentions and let a future simulator apply its declared intrabar policy.

Momentum cutoffs default to RS percentile 80/60 and two deterioration observations; these are provisional research settings. Current trailing support is an explicit supplied reference through `tighten_stop`; automatic strong/normal SMA/swing reference selection and full earnings-warning deduplication remain limited. No broker action is performed.

## Historical daily-bar simulation

`HistoricalBacktester.run_integrated` seeds a local split-adjusted candle repository and calls the real `StockAnalysisPipeline` and `CandidateTradeWorkflow` after each supplied XNYS session close. SIP decisions use close plus `ALPACA_SIP_DELAY_MINUTES` (minimum 15); the XNYS calendar supplies the actual close, including early closures. This is the proposal decision timestamp, and no signal is backdated to the candle close. Simulated entries remain next-session eligible. Feed metadata is fixed per candle database; IEX and SIP data cannot be silently mixed. SIP volume scoring is available only from valid SIP session bars. Services and input records are supplied per session, so historical universe, classifications, company identity, regime, and verified earnings schedules must be point-in-time inputs.

The simulator uses next-session limit orders, participation-limited fills, reserved cash, commissions, adverse slippage, gap-aware protective stops, partial target fills, adverse-first daily-bar ambiguity handling, tightening-only trails, mark-to-market equity, and XNYS rollovers for daily loss and persistent high-water drawdown latches. SPY benchmark return is aligned across the run's sessions and uses split-adjusted close-to-close price return; dividends are excluded. Outputs include fills, orders, equity and benchmark curves, closed/open trade records, realized R, exposure, rejection/risk events, scan IDs, and strategy/regime/VCP-confidence attribution. Short-period annualized return and trade frequency remain undefined.

**Research policy inputs:** the scanner requires complete fundamental, classification, earnings and market evidence. The integrated path also requires explicit aggregate risk, aggregate capital, and per-position capital settings. The 3% / 80% / 20% values in the decision register are research settings and must be selected in the session-input file; they are not installed as operational defaults. No missing gate is relaxed. The synthetic end-to-end fixture supplies deterministic verified inputs and is not evidence of a trading edge.

CLI:

```bash
swing-trader-backtest candles.json --start 2020-01-01 --end 2024-12-31 --equity 10000 --output run.json
swing-trader-backtest candles.json --proposals proposals.json --start 2020-01-01 --end 2024-12-31 --equity 10000
swing-trader-backtest candles.json --session-inputs sessions.json --database backtest.sqlite --risk-state-database run-risk.sqlite --start 2020-01-01 --end 2024-12-31 --equity 10000 --output run.json
```

Prepare a cached historical dataset and readiness manifest with the project venv:

```bash
PYTHONPATH=src .venv/bin/python -m swing_trader.backtest.prepare_dataset prepare.json --output-dir datasets/research --database datasets/cache.sqlite
PYTHONPATH=src .venv/bin/python -m swing_trader.backtest.cli datasets/research/candles.json --session-inputs datasets/research/session_inputs.json --dataset-manifest datasets/research/manifest.json --database datasets/cache.sqlite --risk-state-database datasets/risk.sqlite --start 2020-01-01 --end 2024-12-31
```

Use the same SQLite path for preparation and the integrated backtest so cached SEC observations are visible to the scanner. The preparation config supplies `symbols`, optional `cik_by_symbol`, `start`, `end`, and an optional `research_inputs` path to a sourced historical session sidecar. CIK strings without provider/source/availability metadata can retrieve SEC data but do not establish point-in-time mapping. The preparer requests 300 prior XNYS sessions for indicator warm-up, includes SPY automatically, and reuses complete cached candle intervals and cached SEC/Finnhub records unless `--refresh` is set. It writes `candles.json`, optional `session_inputs.json`, and `manifest.json` with hashes, coverage, exact gate blockers, missing inputs, provenance limitations, and strict/research suitability. It does not create historical classifications, universe membership, earnings dates, SPX/NDX, breadth, or VIX records. Current asset snapshots are optional diagnostics only and are never treated as historical membership. The backtest CLI validates a manifest's candle hash, split adjustment, and date range; strict mode rejects manifests that are not marked suitable.

The candle JSON is an array of objects with `symbol`, aware ISO `timestamp`, `open`, `high`, `low`, `close`, and `volume`; include SPY on every simulated session for benchmark results and enough earlier history for the scanner's 252-session indicators. `--proposals` remains a lower-level execution-only mode accepting Python `Proposal` fields. The integrated `--session-inputs` JSON contains a `portfolio_policy` object with `max_aggregate_risk_pct`, `max_capital_exposure_pct`, and `max_single_position_capital_pct`, plus one record per XNYS session. Each session record has `date`, `watchlist`, point-in-time `assets`, `classifications`, `company_identifiers`, raw `market_regime` inputs (`indices`, `breadth`, `vix`), reliable `earnings` records and optional `strategies`. The scanner reads previously stored SEC observations and earnings surprises from the `--database` SQLite file; this command never fetches providers. Unknown fundamental data remains indeterminate and blocks proposals. `--risk-state-database` stores persistent latches; use a separate file for each independent simulation. `--strict-pit` is a caller certification that the supplied historical universe and data versions are verified. Research mode records unresolved point-in-time and survivorship limitations. Metrics are research diagnostics, not evidence of profitability.

### Exploratory component outcome studies

Component studies analyze closed trades from **two independent backtests** using explicit, nonoverlapping development and out-of-sample ranges. They compare BREAKOUT/PULLBACK, VCP confidence, relative-strength percentile, SPY trend, 20-session realized SPY volatility and SMA50 participation within the selected cohort. Each trade is compared with SPY over its entry-to-exit session window. Results include trade counts, valid sample sizes, win rates, mean/median and quartile returns, expectancy, SPY comparisons, and sequential trade drawdown; source-run portfolio drawdowns are also shown separately. They are exploratory associations and do not change strategy scoring or authorization. Missing mandatory gates are `NOT_REEVALUATED_BY_COMPONENT_STUDY`, never PASS. Open/unfilled trades are counted but excluded from return statistics.

Create a cohort file. `current_watchlist: true` forces a prominent potential-survivorship-bias limitation:

```json
{
  "name": "Current 50-stock watchlist",
  "symbols": ["AAPL", "MSFT", "NVDA"],
  "source_description": "Explicit current research watchlist",
  "current_watchlist": true
}
```

Run the same prepared SIP candle dataset through development and out-of-sample ranges separately. Session sidecars must cover each run's full XNYS range and use the existing strict input contracts. Give each run its own risk-state database; both immutable backtest records go into the same backtest database:

```bash
PYTHONPATH=src .venv/bin/python -m swing_trader.backtest.cli datasets/sip/candles.json \
  --session-inputs datasets/sip/development-sessions.json --dataset-manifest datasets/sip/manifest.json \
  --database datasets/component-runs.sqlite --risk-state-database datasets/development-risk.sqlite \
  --start 2018-01-02 --end 2021-12-31 --equity 10000 --output datasets/development-run.json

PYTHONPATH=src .venv/bin/python -m swing_trader.backtest.cli datasets/sip/candles.json \
  --session-inputs datasets/sip/oos-sessions.json --dataset-manifest datasets/sip/manifest.json \
  --database datasets/component-runs.sqlite --risk-state-database datasets/oos-risk.sqlite \
  --start 2022-01-03 --end 2025-12-31 --equity 10000 --output datasets/oos-run.json
```

Copy each printed `run_id` into the study command. The study verifies the candle file hash and that the manifest declares SIP and split adjustment:

```bash
PYTHONPATH=src .venv/bin/python -m swing_trader.backtest.component_cli datasets/sip/candles.json \
  --manifest datasets/sip/manifest.json --backtest-database datasets/component-runs.sqlite \
  --development-run DEVELOPMENT_RUN_ID --out-of-sample-run OOS_RUN_ID \
  --cohort datasets/component-cohort.json --output datasets/component-study.json
```

The study and source backtests are persisted immutably and appear under **Backtests → Exploratory component research** in the dashboard. A component study cannot make a non-actionable proposal executable; if mandatory inputs block all source-run entries, the study reports empty/low samples. The current local `datasets/` directory has cached SQLite files but no prepared candle manifest plus full point-in-time session sidecars and independent runs, so no meaningful real-data component results can be calculated here without supplying those inputs. No provider requests were made for this study.

Example:

```python
from decimal import Decimal
from swing_trader.analysis import MarketRegimeEngine, MarketRegimePolicy

policy = MarketRegimePolicy(
    unfavorable_price_below_200_sma=True,
    unfavorable_50_slope_below_pct=Decimal("-1.0"),
)
assessment = MarketRegimeEngine(policy).assess(as_of, (spx, ndx), breadth, vix)
print(assessment.classification, assessment.permitted_risk_pct)
```

## Stock-analysis candidate ranking

`StockAnalysisPipeline` composes the active Alpaca asset directory, stored/retrieved completed daily bars, the seven-criterion fundamental service, the eight-condition Trend Template, universe-relative strength, VCP measurements, and the 100-point technical score. Fundamentals and universe eligibility remain hard gates; incomplete component scores are explicitly partial and cannot qualify a candidate.

The full-universe scan uses Alpaca's current active US-equity asset directory. Use a supplied watchlist for development or historical scans:

```python
from datetime import datetime, timezone

from swing_trader.analysis import CompanyIdentifier, StockAnalysisPipeline
from swing_trader.data import AlpacaMarketDataClient
from swing_trader.screening import FundamentalScreeningService
from swing_trader.storage import (
    SQLiteAnalysisScanRepository,
    SQLiteDatabase,
    SQLiteFundamentalRepository,
    SQLiteHistoricalCandleRepository,
)
from swing_trader.universe import (
    AlpacaAssetUniverseProvider,
    MarketCapCategory,
    SecurityClassification,
)

database = SQLiteDatabase()
fundamentals = SQLiteFundamentalRepository(database)
pipeline = StockAnalysisPipeline(
    AlpacaAssetUniverseProvider(),
    SQLiteHistoricalCandleRepository(database),
    SQLiteAnalysisScanRepository(database),
    market_data_client=AlpacaMarketDataClient(),
    fundamental_screening=FundamentalScreeningService(fundamentals),
)
scan_time = datetime.now(timezone.utc)

# Supply classification and ticker-to-CIK records with real source provenance.
scan = pipeline.scan(
    watchlist=["MSFT"],
    classifications={
        "MSFT": SecurityClassification(
            symbol="MSFT",
            individual_stock=True,
            is_etf=False,
            is_otc=False,
            is_leveraged=False,
            industry="Software",
            market_cap_category=MarketCapCategory.LARGE,
            market_cap=Decimal("3000000000000"),
            provider="your-classification-source",
            source_id="source-record-id",
            available_at=scan_time,
        )
    },
    company_identifiers={
        "MSFT": CompanyIdentifier(
            symbol="MSFT",
            cik="0000789019",
            provider="your-ticker-cik-source",
            source_id="source-record-id",
            available_at=scan_time,
        )
    },
)
print(scan.status, scan.candidates)
persisted = SQLiteAnalysisScanRepository(database).get_scan(scan.scan_id)
```

The classification and ticker-to-CIK records above are examples of the required shape; replace their providers, source IDs, classifications, and availability timestamps with verified data. Alpaca's asset listing does not identify ETFs, leveraged products, industry, or market-cap category. Missing or future-dated classifications remain indeterminate and cannot qualify. No classification or historical ticker-to-CIK provider is bundled yet. For historical scans, the current Alpaca asset directory is not used if it was retrieved after the requested `as_of`; a supplied watchlist does not make unavailable historical listing metadata appear valid. Fundamental filings, classifications, ticker-to-CIK mappings, and daily candles are all cut off at the scan's aware `as_of` timestamp/session.

Universe defaults are NYSE/NASDAQ, share price >=$5, and 50-session average dollar volume >=$10 million; configure price and liquidity thresholds with `UniverseRules`. The eight Trend Template conditions, RS percentile >=80, and complete technical score >=75 are hard requirements. The initial technical allocations are 20/20/25/20/15 points for trend/relative strength/VCP/entry/market conditions; trend gives 2.5 points per passing condition, RS maps the 1–99 universe percentile linearly to 16 points and industry percentile to 4 points, with a 2-point >=90 bonus (capped at 100), and market conditions use 5 points per passing measure. VCP confidence maps linearly to its 25-point component. Entry and broad-market points use the component measurements and explanations stored in each result. These are explicit initial scoring mappings for requirements that specified component totals but not sub-component formulas.

The VCP result is a heuristic confidence score based on the configured prior-advance/base windows and the five requested evidence weights; it is not a prediction or certainty. Each result stores the individual measurements, failure/indeterminate reasons, data freshness, scan rules, and exact candle inputs. Scan rows are append-only and can be retrieved by their deterministic `scan_id` or through `get_latest_scan(as_of=...)` for downstream scanner integration. Historical candle snapshots make a scan reproducible, but Alpaca can revise adjusted historical prices; the existing candle store does not provide point-in-time versions of later vendor corrections or corporate-action adjustments. Live Alpaca behavior has not been verified by the automated tests.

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

# Public data snapshots and trader intelligence research

Current forward-only universe/reference/calendar snapshots can be collected alongside dataset preparation. This does not backfill historical membership or establish when calendar events were first published:

```sh
PYTHONPATH=src .venv/bin/python -m swing_trader.backtest.prepare_dataset prepare.json \
  --output-dir datasets/research --database datasets/research.sqlite \
  --collect-forward-snapshots
```

Only configured providers are called: Alpaca’s current active asset directory, SEC current ticker/CIK reference map (requires `SEC_USER_AGENT`), and Finnhub current calendar (requires `FINNHUB_API_KEY`). Snapshots are append-only in the supplied local database. They are not used to certify historical sidecar records. SEC current mappings are not historical identity history; Finnhub calendar retrieval does not verify the original announcement timestamp. No FRED index series is imported because the public SP500, NASDAQ100 and VIXCLS series include third-party rights restrictions.

Trader intelligence is an independent observation-only research CLI. Import a JSON array containing trader/source metadata and any explicitly disclosed details:

```sh
PYTHONPATH=src .venv/bin/python -m swing_trader.trader_intelligence.cli \
  --database datasets/research.sqlite import observations.json
```

Records require a registered trader ID, source URL, signal and observation kinds, and retrieval timestamp (filled at import if omitted). Publication timestamps are usable for as-of comparisons only when the input explicitly marks them verified and verification status permits it. Imports store metadata and URLs, not scraped source content. Compare a saved candidate export and candle export:

```sh
PYTHONPATH=src .venv/bin/python -m swing_trader.trader_intelligence.cli \
  --database datasets/research.sqlite compare --run-id run-001 \
  --candidates candidates.json --candles candles.json --horizon-sessions 20
```

Results report candidate overlap, independent trader count, signal-type agreement, publication lag and subsequent price-path return/MFE/MAE by candidate regime. These are not disclosed-trade returns. The module does not feed the scanner or backtester baseline. Overlap rank/filter are unapproved research variants and require separate evaluation and owner approval before adoption. Source access and licensing must be checked; the registry includes Minervini, Kullamägi, Shannon and a historical O’Neil methodology reference, but performs no automated scraping.

## Daily research and dashboard

The daily command accepts a bounded explicit watchlist (default cap 250, configurable up to 1,000) and runs only after the current XNYS session has closed and the selected feed delay has elapsed. Set `RESEARCH_MAX_SYMBOLS` deliberately to the largest reviewed watchlist size. The real scanner applies its existing verified eligibility, classification, fundamental, technical and risk gates; missing evidence remains indeterminate. Historical bars are requested in batches of up to 100 symbols, provider request pacing is configurable, and fresh complete SEC ticker-map and exact-window Finnhub calendar snapshots are reused within their documented cache windows. The prospective scan timestamp advances to the actual availability of collected assets and candles; historical scans retain their supplied as-of cutoff. A unique session-date claim prevents duplicate runs, and stale or failed runs need explicit recovery.

Create `daily-research.json`:

```json
{
  "symbols": [
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "AVGO", "BRK.B", "JPM",
    "V", "MA", "LLY", "XOM", "UNH", "COST", "WMT", "PG", "JNJ", "ORCL",
    "NFLX", "CRM", "ABBV", "BAC", "HD", "KO", "MRK", "CVX", "CSCO", "AMD",
    "PEP", "TMO", "ACN", "MCD", "ABT", "IBM", "LIN", "WFC", "GE", "NOW",
    "CAT", "INTU", "DIS", "QCOM", "TXN", "AMGN", "PM", "ISRG", "GS", "RTX"
  ],
  "market_regime_configuration": "sip_proxy_research",
  "sector_reference_symbols": ["XLB", "XLC", "XLE", "XLF", "XLI", "XLK", "XLP", "XLRE", "XLU", "XLV", "XLY"],
  "schedule": {"enabled": false, "poll_seconds": 30}
}
```

Run after the close and check session readiness without provider calls:

```sh
PYTHONPATH=src .venv/bin/python -m swing_trader.research.cli daily-research.json \
  --database datasets/daily-research.sqlite --feed sip
PYTHONPATH=src .venv/bin/python -m swing_trader.research.cli daily-research.json \
  --database datasets/daily-research.sqlite --check-session
```

For a failed or stale interrupted run, inspect its stored status and retry with `--recover`. To opt in to the continuous scheduler, set `schedule.enabled` to `true` and run:

```sh
PYTHONPATH=src .venv/bin/python -m swing_trader.research.cli daily-research.json \
  --database datasets/daily-research.sqlite --feed sip --schedule
```

Scheduling remains off unless both the config and `--schedule` opt in. It uses XNYS session closes plus the configured SIP delay, persists heartbeat/next-run status, and relies on the same durable per-session duplicate claim after restart. Telegram delivery is enabled only when both `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are set. Event IDs are persisted before delivery; uncertain delivery errors are not automatically replayed because Telegram has no idempotency key. Notifications cover completed runs, qualified candidates, hypothetical proposals, detected risk restrictions, near-term earnings observations and run errors. No live or paper orders are submitted.

Test the configured Telegram connection any time, including outside market hours, without a research config or database:

```bash
PYTHONPATH=src .venv/bin/python -m swing_trader.research.cli --test-telegram
```

This sends exactly one fixed harmless test message through the existing notifier and exits before session checks or scan setup. Output reports only delivery success or a sanitized failure category; bot tokens, chat IDs, and raw transport exception text are not printed. The notifier continues to use certifi-backed TLS certificate and hostname validation. Exit code is 0 on delivery and 1 on configuration or delivery failure.

Current SEC ticker maps and SIC are forward snapshots only; missing security-class evidence remains indeterminate. Exact SPX/NDX/VIX history remains unavailable without separately entitled, rights-cleared index data. The explicit SPY/QQQ proxy configuration supplies only the two index price inputs; VIX and breadth remain required, so the regime is still indeterminate when either is missing. Finnhub calendar retrieval records actual retrieval time but not the schedule's original publication time; missing or incomplete schedules remain blockers. Expanded scanning does not claim that the configured symbols are a historical universe.

The sample config lists 50 liquid large-cap research candidates, but they are not pre-certified as eligible: every session still requires current listing checks and provenance-bearing classification. Finnhub's current US symbol directory integration can certify a requested `Common Stock` type when configured; absent/unrecognized security types remain indeterminate and cannot pass the existing universe gate. Proxy regime mode explicitly requires `--feed sip` and uses SIP SPY/QQQ for the same index trend calculations. VIX and complete verified breadth are still mandatory. For exact-index runs use a separate JSON config with `market_regime_configuration: "exact_index"`; exact and proxy configurations never fall back to each other.

IWM, RSP and configured sector ETF reports are descriptive only: relative strength versus SPY, 50/200-day trend, participation, sector rotation and reference agreement/divergence. They contribute zero points and add no qualification gates.

Run the bounded 50-stock prospective pilot from the VS Code terminal after the XNYS close and configured SIP delay. The app loads configured credentials from `.env`; no credentials are needed on the command line:

```sh
cd /path/to/SwingTrader
PYTHONPATH=src .venv/bin/python -m swing_trader.research.cli daily-research.json \
  --database datasets/daily-sip-proxy-pilot.sqlite --feed sip
```

Use a new database path for the SIP configuration; existing IEX/SIP metadata is never relabeled. This command runs the actual scanner and provider collection, so Finnhub pacing applies. A 50-stock SIP scan has completed with Finnhub earnings-calendar/security-type snapshots and sector references. That successful prospective workflow does not establish a rights-cleared point-in-time VIX source or complete eligible-universe breadth; missing mandatory regime evidence remains indeterminate.

The command prints live per-provider progress to stderr by default, including symbols processed, provider state, elapsed time and errors; completed result JSON remains on stdout. Pass `--quiet-progress` to suppress updates. Market-reference output includes 20-session annualized SPY realized volatility and SMA50/SMA200 participation for scanner-verified eligible watchlist members. It reports coverage, denominator, and contributing/missing symbols; it is not full-market breadth and cannot satisfy the mandatory regime breadth gate. Realized SPY volatility does not substitute for VIX.

Cboe's public VIX CSV is not imported. The source publishes daily closes but not the row-level public-availability time required by the regime gate, and Cboe's current policy requires advance approval and a signed license for the requested local storage/use. See [DATA_PROVIDER_ASSESSMENT.md](docs/DATA_PROVIDER_ASSESSMENT.md).

Launch the green-themed dashboard against the local research database:

```sh
PYTHONPATH=src .venv/bin/streamlit run src/swing_trader/dashboard/app.py
```

Set the research and backtest SQLite paths in the sidebar; relative paths resolve from the app launch directory or repository root, and the resolved path is shown. The dashboard selects the scan referenced by the latest completed daily run, displays all candidate statuses and flattened gate results, and tolerates absent optional tables in older databases. It separates proposals and later market-path observations, trader overlap, backtests, source coverage and system health. It displays feed, decision availability timestamp and configured delay. It has no broker order controls; proposal records are not positions or fills. Backtest trades are simulated. No live portfolio connection is exposed.

### Provider coverage and cost review

See [DATA_PROVIDER_ASSESSMENT.md](docs/DATA_PROVIDER_ASSESSMENT.md) for reviewed samples, coverage, point-in-time limitations, license notes and published costs. Alpaca IEX is exchange-specific and its volume is not consolidated; the runner blocks IEX-based breakout volume confirmation. The configured account previously returned delayed historical SIP bars for AAPL and SPY. The expanded 64-symbol SIP pilot was blocked by DNS resolution before entitlement could be assessed. No subscription was purchased or recommended. Exact SPX/NDX/VIX history still needs rights and endpoint validation; explicitly selected SPY/QQQ proxy use is research-only and does not replace mandatory VIX or breadth.

### Docker and cloud deployment

The Docker image and Compose configuration provide separate dashboard and one-shot research-runner services. Compose persists SQLite in a named volume, keeps the dashboard bound to localhost, and injects secrets from the runtime environment. The job waits on the XNYS session close and configured SIP delay:

```sh
docker compose build
docker compose up -d dashboard
docker compose run --rm research-runner
```

SQLite online backup and safe restore commands are available as `swing-trader-db backup ...` and `swing-trader-db restore ...`. The full migration, scheduling, Access/Tunnel, backup/recovery and cost instructions are in [CLOUD_DEPLOYMENT.md](docs/CLOUD_DEPLOYMENT.md). Cloudflare Containers are not yet approved for production use with the current SQLite repositories because their local disk is ephemeral; D1 and Durable Object SQLite require a storage adapter. The ready remote path is a VM with a persistent disk behind Cloudflare Tunnel and Access. No Cloudflare resources were created.
