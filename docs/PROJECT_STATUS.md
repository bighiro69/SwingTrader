# SwingTrader — project status

**Status checked: December 22, 2026.** This checkout contains substantial uncommitted work. No files were staged or committed. The historical backtester now has an integrated local research workflow; this is not evidence of a profitable strategy and does not enable broker execution.

## Delayed historical SIP availability

The Alpaca historical SIP read was explicitly requested with `feed=sip` using the existing free account. One split-adjusted daily bar each for AAPL and SPY was returned for the completed 2026-12-18 session, with no API error. This verifies delayed historical SIP entitlement for this account and endpoint; it does not verify realtime/latest SIP access, broader listing coverage, plan terms for other uses, or data redistribution rights. The request was read-only and no orders were submitted.

`ALPACA_SIP_DELAY_MINUTES` defaults to 15 and rejects smaller values. Historical SIP query end timestamps are clamped to at least 15 minutes before request time. Daily scan eligibility and integrated backtest decision timestamps use the actual XNYS close plus the configured delay (including early closes). Stored candle databases remain feed-specific, retrieval timestamps are persisted, and IEX volume cannot satisfy consolidated-volume gates. The dashboard exposes feed, decision timestamp and delay. The exact pilot command used was a bounded `AlpacaMarketDataClient` call for `("AAPL", "SPY")` from 2026-12-18 through 2026-12-18 with `alpaca_data_feed="sip"`.

## Dataset preparation and real-data readiness

`HistoricalDatasetPreparer` is exposed as `python -m swing_trader.backtest.prepare_dataset`. It fetches/caches split-adjusted stock/SPY daily bars with 300 prior XNYS sessions, validates session coverage and latest-session freshness, caches complete candle ranges, retrieves/caches SEC company facts and Finnhub quarterly surprise records, optionally records a current Alpaca asset directory snapshot (never used as historical membership), validates a supplied historical-input sidecar, and writes a dataset manifest. The manifest identifies provider/feed/adjustment, per-symbol availability and retrieval ranges, coverage, source categories, SHA-256 hashes, gate statuses, missing inputs and limitations. `--refresh` explicitly re-requests cached provider data. No duplicate provider request is made for a full stored candle interval, existing SEC payloads, or cached Finnhub observations.

Example preparation config (`prepare.json`):

```json
{
  "symbols": ["AAPL"],
  "cik_by_symbol": {
    "AAPL": {
      "cik": "0000320193",
      "provider": "owner_supplied",
      "source_id": "mapping-record-id",
      "available_at": "2023-01-01T00:00:00Z"
    }
  },
  "start": "2024-01-02",
  "end": "2024-12-31",
  "research_inputs": "historical-session-inputs.json"
}
```

Prepare and run with:

```sh
PYTHONPATH=src .venv/bin/python -m swing_trader.backtest.prepare_dataset prepare.json \
  --output-dir datasets/aapl-2024 --database datasets/research-cache.sqlite
PYTHONPATH=src .venv/bin/python -m swing_trader.backtest.cli \
  datasets/aapl-2024/candles.json --session-inputs datasets/aapl-2024/session_inputs.json \
  --dataset-manifest datasets/aapl-2024/manifest.json --database datasets/research-cache.sqlite \
  --risk-state-database datasets/aapl-2024/risk-state.sqlite --start 2024-01-02 --end 2024-12-31
```

The sidecar must contain one session record per XNYS session, an explicit as-of universe and asset records, timestamped/provenance-bearing CIK and security-classification data, references matching the selected regime configuration, breadth, VIX, earnings records and a portfolio policy. Exact-index mode requires exact SPX/NDX. The separately approved proxy research mode requires declared SIP SPY/QQQ. The preparer rejects future or timezone-naive evidence and cross-configuration reference substitution. CIK strings without provenance may be used to fetch SEC records but remain unverified and prevent strict readiness. The CLI checks the candle-file hash, adjustment and requested range against the manifest; strict mode also rejects manifests marked unsuitable.

### Bounded real-data pilot

Using the existing configured read-only providers, the pilot requested AAPL and SPY split-adjusted IEX candles from **2023-10-26 through 2025-01-10**, covering a requested simulation window of **2025-01-06 through 2025-01-10**:

- AAPL: **303** bars total, including 299 warm-up sessions; **4/4** requested XNYS sessions present (Jan 9 was an exchange closure); no missing target sessions.
- SPY: **303** bars total, including 299 warm-up sessions; **4/4** requested XNYS sessions present; no missing target sessions.
- SEC EDGAR: AAPL CIK `0000320193`, complete retrieval flag, **1,632** observations and **342** data-quality issues, persisted in the local pilot cache. The as-of 2025-01-10 screen used **1,488** observations. This is SEC data retrieved now with filing availability retained; it is not an immutable point-in-time vendor snapshot.
- Finnhub: not configured (`FINNHUB_API_KEY` absent); no key value was read or printed.
- Not obtained: historical membership, historical classifications, provenance-bearing point-in-time ticker/CIK mapping, reliable future earnings calendar, exact SPX/NDX history, market breadth and VIX. No ETF proxies were substituted.

The dataset is **not suitable for strict or integrated research-mode simulation**. Current manifest gate blockers for AAPL are `quarterly_eps_growth_yoy:FAIL`, `quarterly_revenue_growth_yoy:FAIL`, `annual_eps_growth:FAIL`, `two_consecutive_quarters_growth:FAIL`, and `earnings_surprises:INDETERMINATE`. It also records `ticker_to_cik:INDETERMINATE` because the pilot mapping had no dated source provenance; historical universe membership, security classification and market regime as indeterminate; earnings calendar as indeterminate; entry evidence, Trend Template, RS and technical score as not evaluated; and portfolio policy as not configured. A meaningful real-data simulation is therefore **not currently possible**; this pilot validates bounded data retrieval and gap reporting only.

## Backtester implementation

`HistoricalBacktester.run_integrated` seeds supplied split-adjusted daily bars into the scanner candle repository and, at each XNYS close, runs the actual `StockAnalysisPipeline` and `CandidateTradeWorkflow`. Session-specific universe membership, classifications, company identifiers, market regime and earnings records are passed as as-of evidence. Indicator snapshots are calculated from the local candle repository. Qualification and proposal services are not replaced with test-only shortcuts. Missing evidence fails closed.

The simulator processes only later XNYS sessions for close-based proposals. It records limit entry orders, partial fills, cash and pending buying-power reservations, fees, slippage, volume participation, target orders, protective stops, gaps and daily OHLC ambiguity. Filled positions are managed by `PositionManager`; trailing references use completed evidence and can only tighten. Stop/target conflicts use the recorded adverse-first policy. Portfolio policy checks include industry and position counts, downside risk, capital exposure, daily loss and persistent high-water drawdown latches. Pending orders are canceled when the risk assessment blocks entries; protective exits remain active.

Results include aligned equity and (when complete) split-adjusted SPY price-return curves, drawdown and trade metrics, open and closed trade history, realized R, capital exposure, costs, strategy/regime/VCP attribution, risk events and data-quality notes. `SQLiteBacktestRepository` stores immutable run snapshots and indexed order, fill, equity, trade, risk, attribution and scan records. The local CLI supports both execution-only supplied proposals and integrated per-session inputs; it makes no live provider calls.

## Deterministic demonstration

`tests/test_backtest_integration.py` runs synthetic XNYS bars through the actual scanner, fundamental screening, ranking, entry detection, proposal workflow, simulator, portfolio controls, benchmark and SQLite persistence. The deterministic fixture asserts:

- Initial equity: **$10,000.00**.
- Ending equity: **$10,088.8814285714** (total return about **0.888814%**).
- Aligned SPY price return: about **0.271581%**; excess return about **0.617233 percentage points**.
- One completed trade, net costs **$0.34**, with realized R above **1.8**.
- Proposal was made after the signal session close and the first fill was on a later XNYS session.

This is a synthetic mechanics check, not market evidence or investment advice. Annualized return and trades/year remain undefined for this short fixture.

## Validation and Python environment

The repository virtual environment is present and includes the declared dependencies plus pytest. The validated interpreter is `.venv/bin/python` (Python 3.15.2); no global packages were installed and no dependencies were removed. Use the local environment explicitly:

```sh
PYTHONPATH=src .venv/bin/pytest -q
.venv/bin/python -m compileall -q src tests
git diff --check
```

Latest comprehensive validation: **164 passed**, including the three dataset preparation/cache/manifest-to-CLI tests; source compilation passed; `git diff --check` passed. No packages were installed globally. The CLIs are:

```sh
.venv/bin/python -m swing_trader.backtest.cli --help
.venv/bin/python -m swing_trader.backtest.prepare_dataset --help
```

## Remaining limitations

- Historical universe membership, delistings, classifications, issuer identities, fundamental publication snapshots, earnings revisions and vendor corrections must be supplied with credible point-in-time provenance. `--strict-pit` only records the caller's certification; it does not independently verify a data vendor's history.
- SPY comparison is a split-adjusted close price return and excludes dividends. It is undefined unless a valid SPY candle exists on every XNYS session in the run.
- Daily OHLC cannot resolve intraday event ordering. The simulator applies adverse-first behavior when a stop and target are both touched; participation and slippage are explicit research assumptions.
- The simulator is local/research only. It does not call Alpaca or other providers, submit paper/live broker orders, or restore a complete simulation through event-sourced replay.
- Historical tests cover mechanics on synthetic fixtures, not strategy efficacy or a statistically meaningful out-of-sample period. Pullback sequence rules and revalidation remain limited; no unapproved policy setting should be treated as operational.

## Next coherent work

Resolve historical universe/classification/identity coverage, exact index/breadth/VIX providers, reliable earnings-calendar and Finnhub access, and versioned vendor revision provenance. Supply and validate a complete historical sidecar before running meaningful multi-regime/out-of-sample research. Keep the broker paper guard in place.
# Market-reference and trader-intelligence milestone (2026-12-22)

## Implemented

- `SECReferenceDataProvider` parses the SEC current ticker/exchange file in both supported field/data and object-row shapes, returns CIKs zero-padded with payload provenance, and captures current submission profiles including SEC SIC text. Scope is explicitly current-only.
- `FinnhubEarningsCalendarProvider` validates symbols, dates, fiscal period and BMO/AMC/DMH/unknown fields. It marks original publication availability unverified and does not treat missing events as evidence of no earnings.
- `calculate_market_breadth` computes breadth only when every sourced eligible member has a valid 50-session history through the matching session date. Missing members fail closed.
- Forward snapshot collection records current Alpaca asset directory, SEC ticker map and configured Finnhub calendar into append-only SQLite snapshots, without claiming those inputs were historical.
- `trader_intelligence` provides an extensible registry, structured provenance-bearing observations, public/manual JSON import, verified-publication as-of filtering, deduplication by trader and underlying signal, candidate overlap/independent source count/strategy agreement/publication lag, and subsequent path return/MFE/MAE/regime records. SQLite persists observations and comparisons. The CLI exposes import and comparison. Trader data has no code path into scanner scoring, qualification or execution.
- Baseline, overlap-rank and overlap-filter variant semantics are implemented for research harnesses; only baseline is observation-independent. Rank/filter policy remains explicitly unapproved and is not selected by the backtester.

## Provider checks and bounded pilot

Official provider documentation reviewed: SEC current ticker map is periodic/current and scope/accuracy are not guaranteed; Finnhub earnings calendar exposes date, symbol, hour, year and quarter but no announcement publication timestamp; FRED SP500/NASDAQ100/VIXCLS are daily-close series with third-party rights restrictions and FRED API-key requirements. Accordingly no FRED values are stored or silently converted to ETF proxies. Public-data source references: [SEC EDGAR access](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data), [FRED SP500](https://fred.stlouisfed.org/series/sp500), [NASDAQ100](https://fred.stlouisfed.org/series/NASDAQ100), [VIXCLS](https://fred.stlouisfed.org/series/VIXCLS), [FRED terms](https://fred.stlouisfed.org/docs/api/terms_of_use.html), and [Finnhub API docs](https://api.finnhub.io/docs/api).

Authorized read-only pilot on 2026-12-22 made one SEC current ticker-map request filtered locally to AAPL/MSFT/NVDA and one Alpaca IEX daily-bars request for AAPL/MSFT/NVDA/SPY over 2026-11-30 through 2026-12-04. SEC returned three complete current mappings (CIKs 0000320193, 0000789019, 0001045810). Alpaca returned 5/5 bars for every requested instrument, `success`, split adjustment, IEX feed. No response payload or credential was saved or printed. This confirms a small recent-data path only.

Remaining material gaps: exact historical SPX, NDX and VIX values with verified point-in-time availability and compatible use rights; a verified historical universe including delisted securities; historical security class and industry; reliable historical earnings announcements/surprises with public availability timestamps and licensing; broad eligible-universe candles for breadth. Current SEC ticker/CIK mapping does not resolve historical identity. Finnhub was not configured in the pilot. Trader source availability is mixed: Minervini and Shannon have public and gated materials, Kullamägi publishes educational/public streams, and O’Neil is methodology-history only. No source is scraped; every observation needs a permitted original URL and its actual timestamps.

Meaningful integrated real-data backtesting remains **not possible** because mandatory point-in-time universe/classification, earnings and market regime evidence is incomplete. The recent AAPL/MSFT/NVDA/SPY pilot does not qualify those candidates or demonstrate strategy edge.

## Commands and validation

Forward snapshots can be collected with `--collect-forward-snapshots` on `swing-trader-prepare-dataset`. Trader observation import/compare examples are documented in README.md. Focused coverage includes SEC response shape, Finnhub timestamp limitations, snapshot idempotency, complete/incomplete breadth, observation verification/no-lookahead, deduplication, outcome path labeling and persistence. Final validation: **172 passed** with `.venv/bin/pytest -q`; `.venv/bin/python -m compileall -q src tests` passed; `git diff --check` passed.

# Prospective research workflow and dashboard (2026-12-22)

`swing_trader.research.cli` runs a manual, session-aware scan for an explicit watchlist of at most 50 symbols. After XNYS close it collects available Alpaca daily candles/current asset directory, current SEC ticker/CIK and SIC reference snapshots and missing SEC company facts, plus configured Finnhub earnings surprises/calendar. Duplicate earnings-surprise calls are suppressed while cached observations are under 20 hours old. It invokes the real `StockAnalysisPipeline`, fundamental screening service, trade-proposal workflow and trader-comparison service. Candidate ranks, failed and indeterminate gates, blocked hypothetical proposals and provider issues are persisted in the shared SQLite database. Later prices are appended as market-path outcomes only for earlier actionable hypothetical proposals; they are not fills or realized returns. There is no broker connection.

XNYS session readiness rejects before-close, weekend and holiday runs; with SIP selected it also waits the configured delay after the actual close. SQLite uses a unique session date with an immediate transaction claim. Concurrent/completed duplicates fail; stale interrupted or failed attempts require `--recover`. This is restart-aware command infrastructure, not an unattended timer. The persistent portfolio policy and exact SPX/NDX/breadth/VIX data are currently unavailable, so the produced market regime is indeterminate and proposals are blocked. Current SEC SIC and ticker snapshots do not certify security class or historical state.

IEX volume is explicitly exchange-specific. For IEX datasets, VCP volume scoring is marked indeterminate and technical scores remain incomplete; daily breakout volume is not confirmed. SIP is treated as consolidated only with valid bars in a SIP-bound dataset. Dashboard displays provider/feed coverage and keeps daily proposals separate from filled positions in simulated backtests. It has no broker controls or live portfolio connection.

The daily-runner smoke invocation using configured providers encountered `URLError` for SEC and Alpaca read-only requests in this environment; no new live data was obtained in that smoke run. The earlier bounded SEC/Alpaca pilot results above remain the last successful provider check. No orders were submitted and no credentials were printed.

Daily SIP regression follow-up: root cause was initialization order. `DailyRunRepository` initialized the shared database first using process-wide feed settings (IEX), before `DailyResearchRunner` constructed its explicitly SIP-configured candle repository. The pipeline then correctly returned SIP configuration, and persistence correctly rejected it against stored IEX metadata. The runner now initializes with its selected feed first, verifies an existing database matches without mutating it, then initializes run persistence. A full synthetic SIP daily workflow exercises runner selection, pipeline retrieval, SIP result metadata and retrieval-time persistence; a separate test confirms an existing IEX database is rejected and unchanged.

Prospective scan timestamp follow-up: readiness still identifies the completed XNYS session and enforces SIP delay, while the persisted scan `as_of` now represents when its collected evidence became available. Daily reference sources are collected first; the scanner then starts at a fresh clock reading and advances to the actual retrieval time of its asset-directory and historical-candle responses. Consequently fresh current assets and CIK identities can qualify evidence for that prospective scan. The automatic advancement is restricted to scans without an explicit `as_of`; historical scans retain their supplied cutoff and continue to exclude later snapshots. Next-session simulated entry eligibility and immutable scan persistence are unchanged.

Validation after this follow-up: **183 passed** with `.venv/bin/pytest -q`; `.venv/bin/python -m compileall -q src tests` and `git diff --check` passed.

# Expanded prospective operations milestone (2026-12-22)

The daily research runner now accepts an explicit watchlist up to `RESEARCH_MAX_SYMBOLS` (default 250, hard cap 1,000), rather than the former 50-symbol bound. The watchlist is still explicit; the Alpaca active asset directory and the original universe evaluator supply current listing, exchange, tradability, price and dollar-volume checks. Security-class/ETF/industry facts remain indeterminate unless verified classification inputs are present. No eligibility gate was relaxed. Alpaca OHLCV retrieval batches at up to 100 symbols per request and applies configurable provider pacing (`ALPACA_REQUESTS_PER_MINUTE`, default 200); Finnhub surprise/calendar calls share a 60/minute default limiter. SEC ticker-map snapshots are reused for up to seven days only when complete and covering the requested symbols; an exact-window complete Finnhub calendar snapshot may be reused for six hours. Fundamentals retain their existing 20-hour cache.

Daily results now persist aggregate `strategy_failure_counts`, separate `missing_data_or_indeterminate_counts`, and per-symbol gate categories. The dashboard shows these beside candidate statuses, provider coverage, scheduler heartbeat/next run and notification delivery health. Telegram is disabled without both configured token/chat ID. Persisted deterministic event IDs deduplicate scan completion, qualified-candidate, hypothetical-proposal, risk restriction, near-term earnings observation and system-error alerts. The event is claimed before send; ambiguous transport failures are surfaced and not auto-replayed. These alerts are informational and never invoke an execution path.

An XNYS scheduler is available through `--schedule`, but requires both that explicit flag and `schedule.enabled=true` in the JSON config. It uses actual session closes, early closes and SIP delay, avoids repeated same-session attempts after process restart via the SQLite run claim, and reports a SQLite heartbeat. `schedule.recover_interrupted` defaults false; set true only if unattended recovery of failed/stale research runs is desired. No scheduler was started during implementation. Existing risk, qualification, next-session, feed separation and trader-intelligence observation-only behavior are unchanged.

Provider gaps remain material. Finnhub free calendar responses do not give the original schedule publication timestamp, current SEC SIC does not certify security type or historical class, SEC current mapping is not historical membership, and no broad verified historical universe/delistings are available. Exact SPX/NDX/VIX index feeds have no validated free rights-cleared integration; the reviewed Alpaca exact-index endpoints require separate index entitlement, while Cboe/Nasdaq require licensing and price/rights validation. ETF proxies are still prohibited. Therefore meaningful strict real-data market-regime backtesting and qualifying prospective proposals remain blocked when these mandatory inputs are absent. No provider purchase or live provider request was made for this milestone.

Added regression tests cover rejection categorization, XNYS next-run calculations including early closes, Telegram delivery deduplication/ambiguous errors and configurable symbol caps. Final validation: **192 passed** with `PYTHONPATH=src .venv/bin/pytest -q`; `.venv/bin/python -m compileall -q src tests` passed; `git diff --check` passed. The dashboard's read-only candidate query returned three evaluations from `datasets/daily-sip-corrected.sqlite`; the older `datasets/daily-sip.sqlite` contains no completed candidate scan and was not modified.

Exact commands and config are in README.md. Provider sample, scope, licensing and published price comparison are in [DATA_PROVIDER_ASSESSMENT.md](DATA_PROVIDER_ASSESSMENT.md). No purchase was made or recommended. Prices referenced at this review: Alpaca $0 Basic/IEX and $99/month Algo Trader Plus; Sharadar Prices $9/month five-year or $39/month / $299/year full history; Finnhub $0 free personal-use and $3,500/month All-in-One billed annually. Cboe/Nasdaq index products require quote/rights follow-up. These provider listings may change and do not validate account entitlements.

# Explicit market-regime proxy and reference observations (2026-12-22)

Added separate exact-index and `sip_proxy_research` market-regime configurations. Exact-index remains the default and requires exact SPX/NDX symbols. Proxy mode requires a SIP-bound candle database/feed, obtains SIP SPY/QQQ histories, derives latest close, SMA50/SMA200 and 10/20-session slopes, and applies the existing engine thresholds. Persistence and scan payloads retain `reference_configuration`, proxy labels and `research_only=true`. VIX and complete eligible-universe breadth remain mandatory in both configurations; missing or unverified data leaves the assessment indeterminate. Proxy and exact inputs cannot be silently mixed, and a backtest uses one configuration per run. Run both separately for comparison.

Added observation-only reference reports for IWM, RSP and configurable sector ETFs. Reports calculate aligned SIP 63/126/252-session excess return versus SPY, SMA50/SMA200 position and SMA50 trend, reference participation, 63-session sector rotation, and agreement/divergence against SPY. Incomplete or non-SIP data is reported as unavailable. The module adds zero technical points and no mandatory qualification gate. Current Finnhub US symbol-type snapshots can establish current Common Stock/ETF status for requested tickers; they do not establish historical classification. Missing classification remains an indeterminate eligibility gate.

The example daily config now contains 50 liquid large-cap symbols, but the list is a research watchlist, not an assertion that those names have passed current or historical eligibility. Current qualification still depends on sourced provider evidence. A bounded 64-symbol/4-session read-only SIP pilot (50 watchlist symbols plus SPY/QQQ/IWM/RSP and 11 sector ETFs) did not reach entitlement or data validation: DNS lookup for `data.alpaca.markets` failed with `gaierror`, and no bars were returned. Finnhub classification was not configured. The earlier successful small SIP pilot remains separate evidence and does not validate this expanded universe.

Proxy-mode tests verify identical regime thresholds, mandatory breadth/VIX, explicit SIP requirement, separate dataset/sidecar labels, mixed-configuration rejection and persisted research-only flags. Reference tests cover aligned histories, sector ranking, participation/divergence, and non-SIP rejection. Missing classifications retain existing fail-closed pipeline behavior. Final validation: **201 passed** with `PYTHONPATH=src .venv/bin/pytest -q`; `.venv/bin/python -m compileall -q src tests` and `git diff --check` passed.

# Prospective VIX and Finnhub integration follow-up

Cboe's public VIX historical page links daily closing values from 1990 to present and says the file is updated daily. The page does not document the original public-availability timestamp per observation. Cboe's Use of Content page requires advance approval and a signed license; the current website terms permit only a single personal noncommercial copy in a limited context and prohibit storing Cboe material in an electronic retrieval system absent written consent. Therefore no automated Cboe download or local CSV importer was added. A user-supplied file without documented data rights and publication timestamps cannot pass the VIX gate. A licensed source or written Cboe permission plus an explicit publication-time contract is still required.

The prospective runner already uses Finnhub current US symbol types and calendar/earnings surprises when `FINNHUB_API_KEY` is set. Decision time now advances to retrieved SEC/Finnhub reference and calendar observations before the scan consumes them. Finnhub calendar requests are bounded to a 30-day forward window; retrieval time is retained and the missing-event/publication-time limitations remain. Exact announced event dates can still block entries through the existing gate; missing calendar records do not prove earnings clearance. Unavailable Finnhub access leaves classification/earnings gates indeterminate. No provider requests were repeated after the recorded DNS failure.

The Cboe CSV must not be used by SwingTrader without written permission covering local storage and personal research, and its daily close date alone does not establish when Cboe publicly published each value. The configured Finnhub security type and earnings adapters are wired into prospective scans; retrieved timestamps advance the scan as-of. VIX and breadth remain unavailable until rights-cleared, point-in-time VIX and a complete eligible-universe breadth source are supplied. Cboe VIX import remains intentionally unimplemented because the available public terms do not permit the required local storage and lack point-in-time publication timestamps. Final validation for this follow-up: **202 passed** with `PYTHONPATH=src .venv/bin/pytest -q`; `.venv/bin/python -m compileall -q src tests` and `git diff --check` passed. One pre-existing Finnhub unit test was made deterministic by explicitly passing an empty key instead of inheriting a configured local environment variable; assertions were unchanged.

# Prospective scan diagnostics and dashboard follow-up (2026-12-22)

The owner reports that a subsequent 50-stock prospective SIP scan completed successfully, including Finnhub earnings-calendar and current security-type snapshots and observational sector references. This supersedes older status notes describing DNS failure as the latest scan result. It does not resolve point-in-time VIX publication or establish complete eligible-universe breadth; the mandatory market regime can remain indeterminate.

SEC persistence diagnostics identify accession and field names when matched filing metadata conflict. Company Facts records without a matching submission accession remain in immutable raw payload storage and issue logs, but are excluded from normalized observations. Matched form/date disagreements bind to the verified submission row and remain indeterminate with mismatch reasons. Duplicate same-accession rows with different retrieval provenance are deduplicated only when authoritative filing fields agree; strict conflicting metadata rejection remains.

The checked-in pilot database contains no SEC payloads or filings for CRM or IBM, and the earlier run persisted only the `FundamentalStorageError` class. The original accession/field mismatch therefore cannot be reconstructed from local evidence. The affected path is corrected and subsequent scans will retain the safe detailed exception message; an authorized local re-collection would establish which exact SEC record was involved.

The daily CLI emits live per-symbol SEC/Finnhub progress, processed/total counts, elapsed time and errors to stderr. Final result JSON stays on stdout; `--quiet-progress` disables updates. Market references include annualized sample-standard-deviation SPY volatility over its latest 20 daily close-to-close returns, and SMA50/SMA200 participation over scanner-verified eligible watchlist members. Denominator, coverage, measured symbols and unavailable symbols are explicit. This is not complete-market breadth and cannot satisfy the regime breadth gate; realized SPY volatility cannot replace VIX.

The dashboard now shows readable regime summaries and per-reference explanations, a 63-session sector excess-return chart, named participation instruments and coverage, SPY volatility, provider coverage, and aggregate rejection reasons split between strategy failures and indeterminate evidence. Reference statistics add no scores or gates.

Regression coverage covers SEC unmatched accessions and retained raw payloads, canonical submission metadata for mismatched Company Facts, duplicate accession handling, participation denominator/coverage, realized SPY volatility, and progress callback shape. Final validation: **205 passed** with `PYTHONPATH=src .venv/bin/pytest -q`; `.venv/bin/python -m compileall -q src tests` and `git diff --check` passed.

# Historical component research (2026-12-22)

Added `ComponentResearchAnalyzer`, immutable component-study persistence and `swing-trader-component-study`. It analyzes closed trades from two independent, nonoverlapping historical backtest runs using an explicit symbol cohort. Integrated backtests now retain candidate RS percentile on each trade alongside entry strategy and VCP confidence. The study derives SPY close/SMA trend and annualized 20-session realized volatility at entry, plus SMA50 participation among selected cohort members with aligned SIP bars. It compares each closed trade with split-adjusted SPY close return over matching entry/exit sessions.

Reports separate development and out-of-sample return quantiles, expectancy, win rate, sample counts, matched SPY performance and excess return, plus sequential trade-sequence drawdowns. Source-run portfolio maximum drawdown is shown separately and is not attributed to a component cohort. Open/unfilled trades are excluded and counted. Every mandatory authorization gate is labeled `NOT_REEVALUATED_BY_COMPONENT_STUDY`; missing evidence is never marked as passing. Current-watchlist cohorts receive an explicit potential-survivorship-bias warning.

The local datasets directory has SQLite research databases but no prepared candle JSON with matching point-in-time session inputs and separate development/out-of-sample runs for this study. No provider requests or fabricated evidence were used. Exact local commands are documented in README.md. Final validation: **209 passed** with `PYTHONPATH=src .venv/bin/pytest -q`; `.venv/bin/python -m compileall -q src tests` and `git diff --check` passed.

# Telegram connection test CLI (2026-12-22)

Added `--test-telegram` to the daily research CLI. It needs no config or database, runs before market readiness and scan setup, sends exactly one fixed harmless message through the existing notifier and reports only success or a sanitized error category. No secret or raw `URLError` text is emitted. The existing certifi TLS context and hostname verification remain enabled. Relevant tests cover fixed message, success, missing configuration, sanitized DNS/transport errors, TLS verification settings, and early CLI exit. A single real configured-chat attempt was made: delivery did not complete because the execution environment could not establish the Telegram connection. No retry was made. Final validation after this change: **213 passed** with `PYTHONPATH=src .venv/bin/pytest -q`; compileall and `git diff --check` passed. See README.md for the command.

Milestone tests cover session close/holidays, duplicate claims and restart recovery, actual pipeline invocation with missing inputs, fail-closed proposal persistence, and IEX-volume score completeness. Latest full suite: **180 passed**; `.venv/bin/python -m compileall -q src tests` passed; `git diff --check` passed. CLI help and session-readiness checks passed without provider requests.

# Cloud deployment preparation (2026-12-22)

Added a non-root Python 3.12 Docker image with pinned runtime requirements, `.dockerignore`, and Compose services for a private read-only dashboard and a one-shot research runner. SQLite uses one shared named volume; secret values are passed as environment variables and excluded from the image context. The runner waits for the actual current XNYS close plus the configured SIP delay, handles early closes and DST through existing readiness logic, skips weekend/holiday invocations, and has a graceful SIGTERM path that records an interrupted run for explicit recovery. Existing unique session claims and persisted Telegram event claims continue to prevent overlapping scans and duplicate notification sends.

Added SQLite online backup/restore commands through `swing-trader-db`. Backups use `sqlite3.Connection.backup()`, run integrity validation, avoid accidental overwrite, and restore only with an explicit replacement flag and a pre-restore safety copy. Documentation covers VM persistent volumes, Cloudflare Tunnel/Access, scheduling, migration, monitoring, backup, recovery and rollback.

Cloudflare Containers remain blocked for production because container local disk is ephemeral and current repositories need a shared SQLite file. Durable Object SQLite and D1 need a repository adapter; R2 backups do not make a live SQLite database durable, and R2 FUSE SQLite locking/recovery behavior was not validated. No resources were deployed, provider requests made, or subscriptions purchased. Published Workers/Containers, R2 and Access cost information is linked in `docs/CLOUD_DEPLOYMENT.md`; estimates are usage-sensitive and do not include unknown account-specific add-ons.

Security audit: `.gitignore` and `.dockerignore` cover `.env`, SQLite files/sidecars, backups, datasets, virtual environments and generated files. `git ls-files` found only `.env.example` among the credential/database/dataset filename patterns checked; no real credentials or local database files were tracked. The dashboard defaults to loopback; remote use requires an Access policy.

Validation for this milestone: full suite **218 passed** with `PYTHONPATH=src .venv/bin/pytest -q`; source and test `compileall` passed; `git diff --check` passed; `compose.yaml` parsed as YAML and contains both service definitions. Docker/Compose executables are absent from the environment, so image build, Compose semantic validation, actual volume recreation persistence, container health, signal behavior in Docker, Tunnel/Access and restore drills remain unverified. See `docs/CLOUD_DEPLOYMENT.md` for the exact commands and limitations.
