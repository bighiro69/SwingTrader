# SwingTrader — strategy specification

**Snapshot:** December 22, 2026. Initial SEPA-inspired growth-stock strategy for research and paper trading; no strategy profitability established. See [DECISIONS.md](DECISIONS.md) for the authority of each parameter. Rules from earlier implementation prompts are retained as the target specification, not proof they are implemented.

## Objectives and operating model

- US equity swing trading, initially long-only, with an intended holding period of 1–4 weeks.
- Daily data drives primary screening and decisions. Intraday refinement can come later with reliable timestamps and volume normalization.
- Begin with assisted automation and a hypothetical $10,000 paper account; eventually progress to supervised paper execution, alerts, persistent scheduling and cloud hosting. No real-money trading is authorized.
- Focus on growth stocks, moderate liquidity, diversification (target 5–8 positions, maximum 8 including pending reservations). Do not force a trade to reach a position-count goal.
- Fundamental qualification is separate from technical scoring. Any failed or indeterminate mandatory gate blocks an entry, regardless of score.

## Universe and data

Initial intended universe: US-listed NYSE/NASDAQ individual common stocks, small/mid/large-cap eligible, minimum price $5, minimum average daily dollar volume $10 million. Exclude ETFs, leveraged products and OTC securities; require reliable security classification, listing status and issuer reference. These numeric universe filters were used in the scanner implementation prompt and are configurable.

Use an issuer CIK rather than ticker alone for SEC data, with point-in-time ticker mappings. Initial fundamental scope is domestic US SEC filers using US GAAP; exclude foreign private issuers/IFRS until separate mapping is implemented. Historical universes must not be reconstructed solely from today's active tickers.

Use completed daily bars and split-adjusted prices (dividend adjustment excluded). Do not combine inconsistent adjustment policies. SPY is the relative performance benchmark and a price-return benchmark where dividends are excluded. SPX and NDX are the intended market-regime index series; if tradable proxies are used, label and approve the substitution rather than silently substituting.

## Strict fundamental screen

Every criterion must pass independently:

| Criterion | Required value |
|---|---|
| Latest quarterly diluted GAAP EPS growth YoY | ≥25% |
| Latest quarterly revenue growth YoY | ≥20% |
| Annual diluted GAAP EPS growth | ≥25%, latest completed fiscal year vs prior |
| Return on equity | ≥17%, annual GAAP net income / average beginning and ending stockholders' equity |
| Quarterly EPS growth acceleration | Latest YoY growth strictly greater than preceding quarter's YoY growth |
| Earnings/revenue consistency | At least two consecutive quarters with positive YoY EPS AND revenue growth |
| Earnings surprises | ≥3 verified beats among latest four reported quarters |

Use directly reported quarterly diluted GAAP EPS; never subtract YTD or annual EPS to create quarterly EPS. Revenue (an additive flow) can be derived from compatible YTD facts with exact fiscal period, metric, units, currency, dimensional scope and provenance. Do not mix basic/diluted, GAAP/adjusted, incomparable concepts or periods. Nonpositive comparison EPS and negative or near-zero equity lead to indeterminate growth/ROE as appropriate, not misleading ratios.

Preserve original filing accessions, SEC acceptance/publication times, fiscal dates, amendments, and calculation inputs. After-close disclosures are not usable for same-session trading decisions; use actual availability and defer date-only information conservatively to next trading session. Missing direct quarterly EPS (including Q4), conflicting or unsupported records, unknown EPS basis, or unverified consensus availability must not count as a pass. Finnhub is the initial experimental earnings-surprise source, not an established point-in-time consensus archive. Historical earnings-surprise records do not establish a verified future earnings schedule.

## Technical qualification

### Trend Template (all eight hard conditions)

1. Stock price above SMA150.
2. Stock price above SMA200.
3. SMA150 above SMA200.
4. SMA200 trending upward.
5. SMA50 above both SMA150 and SMA200.
6. Stock price above SMA50.
7. Price at least 30% above its 52-week low.
8. Price within 25% of its 52-week high.

Calculate with completed daily bars, using the existing indicator definitions. SMA50/SMA150/SMA200 and other indicators must be computed from a consistent adjusted data series, with sufficient valid history. Exact trend lookback choices must be explicit in policy rather than silently changed.

### Relative strength (not RSI)

Compute 3-, 6- and 12-month performance against SPY (63/126/252 trading-session horizons), with weights 50% / 30% / 20%. Rank eligible scanned securities on a 1–99 percentile scale; require RS ≥80. RS ≥90 receives additional technical credit; industry-relative strength contributes where valid but is not a hard gate. Missing stock or benchmark data makes RS indeterminate. A watchlist percentile is not a claim about the entire market; store the ranking population and methodology.

### Volatility contraction pattern (VCP)

Initial research detection: meaningful preceding advance ≥30%, 2–4 identifiable contractions, generally shallower successive pullbacks, declining volume during consolidation, tighter price action near a defensible resistance/pivot. Return measured evidence and a confidence score, not certainty. No future swing confirmations or fabricated pivot.

VCP evidence weights: shrinking contractions 30%, volume contraction 25%, pivot tightness 20%, prior uptrend quality 15%, consolidation structure 10%.

### Technical scoring

| Component | Points |
|---|---:|
| Trend strength | 20 |
| Relative strength | 20 |
| VCP | 25 |
| Entry setup | 20 |
| Market conditions | 15 |
| **Total** | **100** |

Require a complete score ≥75 and every mandatory qualification gate. Do not redistribute absent points or double-count evidence. If a scoring subformula remains undefined, explicit provisional research configuration or incomplete score is preferable to guessing. Fundamental results are hard gates, not points. Distinguish ranked/developing setups from a confirmed entry and actionable hypothetical proposal.

## Market regime and allowed risk (approved)

The approved baseline uses exact SPX and NDX with completed daily bars, valid timestamps and sufficient history. A separately approved **research-only** configuration may use explicitly labeled SIP-feed SPY and QQQ as price/average/slope proxies for SPX and NDX. It applies the same calculations and thresholds below. It is not the exact-index strategy, cannot silently fall back to or from exact indices, and must not be described as an exact-index result. This proxy configuration is for comparative research only and is not a new operational authorization rule.

An individual index is:
- FAVORABLE: price above SMA50 AND SMA200, SMA50 above SMA200, and both averages rising.
- UNFAVORABLE: price below SMA200 OR (SMA50 below SMA200 AND SMA50 falling).
- MIXED: other valid combinations.
- INDETERMINATE: insufficient/unreliable data or policy.

Slope lookbacks of 10 sessions for SMA50 and 20 sessions for SMA200 are provisional and configurable.

Market breadth: percent of eligible stocks above own SMA50. Strong >60%; mixed 40–60%; weak <40%. Use a documented and sufficiently covered population. VIX normal <20; elevated 20–30; high >30. VIX cannot independently establish UNFAVORABLE. Exact and proxy configurations both still require verified VIX and complete eligible-universe breadth. SPY/QQQ substitution does not replace or relax either input.

Prospective observation-only watchlist participation may report the fraction of verified eligible watchlist names above SMA50 or SMA200, with measured coverage and the eligible-member denominator. This is a watchlist diagnostic, not complete market breadth and cannot satisfy the required regime breadth input. Annualized 20-session realized SPY volatility and IWM/RSP/sector participation and rotation are also observation-only. Realized SPY volatility does not replace VIX. None of these additional references scores or qualifies a candidate.

Separate component outcome studies may describe historical associations for breakout versus pullback entries, VCP confidence, RS percentile, SPY proxy trend, realized volatility and an explicit cohort's SMA50 participation. These are exploratory conditional outcomes from separately simulated trades. They do not indicate omitted mandatory gates passed and cannot change qualification or trade authorization. A current watchlist applied to past periods is potentially affected by survivorship bias.

Overall:
- FAVORABLE: both indices favorable, breadth strong, VIX normal, all required inputs valid/fresh.
- UNFAVORABLE: either index validly establishes an unfavorable condition.
- CAUTIOUS: neither is unfavorable and at least one favorable condition is unmet, all required inputs valid.
- INDETERMINATE: missing, stale, contradictory or unreliable mandatory data unless valid evidence independently establishes unfavorable conditions.

| Regime | Planned new-trade risk (% of current equity) | On $10,000 |
|---|---:|---:|
| Favorable | 0.50% | $50 |
| Cautious | 0.25% | $25 |
| Unfavorable | 0% | $0 |
| Indeterminate | 0% | $0 |

These are the current regime-based sizing rules, superseding the much earlier exploratory 2.5% per-trade preference. They are backtest/paper hypotheses, not guaranteed loss limits. Daily loss limit is separate (see below).

## Entries

Confirmed entries require an independently validated setup, all qualification gates, an allowed regime, a valid risk calculation, earnings clearance, fresh data and complete health/policy checks.

**Breakout:** recognizable consolidation/VCP with prior resistance/pivot; a completed candle crosses above the pivot with volume confirmation and defensible structural invalidation. Provisional volume categories: ≥1.4× 50-day average strong, ≥1.2× and <1.4× moderate, <1.2× weak. Weak/unknown volume cannot confirm a breakout. Maximum extension 5% above pivot. Do not compare incomplete intraday volume to full-day volume as if confirmation; use time-of-day normalization when independently verified.

Volume feed coverage is part of the evidence. Alpaca IEX captures one venue, not consolidated US-market volume. IEX bars must not be represented as market-wide breakout/VCP volume: the pipeline marks volume-dependent VCP scoring indeterminate, leaves the complete technical score unavailable and blocks hypothetical breakout confirmation. Consolidated SIP may support the volume comparison only when valid SIP bars are retrieved or loaded from a database bound to SIP. The repository's account returned delayed historical SIP bars for AAPL and SPY. SIP-derived decisions are timestamped no earlier than the XNYS session close plus a configurable delay of at least 15 minutes (including early closes); orders remain eligible only on subsequent sessions.

**Pullback:** qualified uptrend; multi-candle retracement toward SMA10, SMA20 or independently confirmed support; declining selling volume and bullish recovery/reclaim; a defined recovery trigger and structural invalidation. Provisional research parameters: within 1.5% of support, pullback volume ≤0.8× average, recovery volume ≥1.0× average, 2-left/2-right swing confirmation, maximum 2% above recovery trigger. Confirmed swing lows are not known until the right-hand candles close. Current implementation is reported simplified; do not claim full sequence detection without evidence.

Signals should distinguish developing, confirmed, rejected, indeterminate and expired. A signal derived from a completed bar never fills retrospectively earlier in that bar.

## Stops, position sizing and reward planning

Place initial stop below defensible breakout/consolidation support or pullback/swing invalidation, with a provisional configurable buffer of 0.5 × ATR14. Require valid positive prices, a stop below entry, valid ATR/structure, freshness and price precision. No arbitrary tightening for attractive quantity/reward calculations. Stop-market is the intended protective order type, subject to execution reality.

Risk budget = equity × permitted regime risk fraction.

Raw per-share risk = entry − stop. Effective sizing risk includes adverse estimated slippage, spread/fees/costs (avoid double counting). Round quantity down under the risk budget and all quantity, cash/buying-power, exposure, pending-reservation and instrument constraints. Default whole shares unless fractional compatibility with the instrument and required order types is established. Reject missing mandatory inputs or zero permissible quantity.

A proposed trade must retain the originating analysis, strategy version, entry/pivot, stop, target levels, quantity/value, planned risk, all gate evidence and rejection/indeterminate reasons. Revalidate against updated inputs before hypothetical execution; no manual PASS booleans in place of available underlying evidence.

Example ($10k favorable research account): $50 risk budget, $101 entry, $98 structure low, ATR14=$2, 0.5 ATR buffer gives $97 stop, $4 raw risk/share. With $0.05 estimated cost/slippage/share, effective sizing risk $4.05, 12 shares maximum before other constraints, $48.60 estimated risk. Actual loss can exceed this due to adverse gaps, liquidity and execution failure.

Target prices are 2R and 3R, not proof of feasible reward. Evaluate overhead resistance and reward feasibility, including costs, under an explicit policy; no invented minimum R threshold. R basis uses original risk distance, not subsequently tightened stops. Before entry calculate planned risk; once actual entry fills are finalized preserve a consistent actual-risk basis and separate costs in net performance.

## Portfolio and earnings controls

Existing intended constraints:
- Maximum eight positions, including pending entry reservations; target five to eight but do not force.
- Maximum two positions per industry group; require reliable classifications.
- Prevent duplicate or conflicting entries; track reservations, shared drivers and correlation warnings where valid.
- Daily loss limit 2.5% of session-start equity. Account for realized/unrealized changes, costs and external cash flows without double-counting. At/above limit block new entries, mark pending entries for cancellation, maintain protective exits. Persist the daily latch across restart and roll over deliberately by exchange session.
- Maximum account drawdown 10% from high-water equity, adjusted coherently for external cash flows; block new entries, flag pending cancellation, require manual review to resume. Persist latch across restart; no silent high-water reset. These daily/drawdown limits were treated as established in implementation prompts; see decision register.

Proposed but not explicitly approved for operational use: aggregate planned downside 3% of equity; capital exposure 80%; single-position allocation 20%. Use only with explicitly selected research policy. Without complete required aggregate policy, no authorization. Distinguish deployed capital from downside risk. Use confirmed fills to change cash/positions; avoid double-counting pending entry reservations.

No new entry within five trading sessions before scheduled earnings; use exchange calendar, release timing (before/after close or unknown), revisions and availability provenance. Missing/unreliable future calendar blocks new entries. Existing positions: warn at five and one sessions; deduplicate by event/date and handle revisions. No automatic earnings liquidation.

## Exit and position management

- Lifecycle: pending entry → open → partial exit → closed; cancelled entry separate. Orders/intentions and fills are distinct. Handle partial fills, weighted entry, original planned stop, actual initial risk, remaining quantity, pending reservations, costs and realized/unrealized P&L.
- Hybrid exits: approximately one-third of original filled position at 2R, one-third at 3R, residual trailed technically. Conserve quantity, handle small lots and partial target fills, never duplicate reservations. Targets are limit intentions; touches are not guaranteed fills.
- Protective stop-market trigger independent of momentum or daily loss latch. Tighten only; never silently remove a protective stop or loosen due to uncertain data. Confirmed fill, not a recommendation, changes quantity/cash.
- Strong momentum: trail using SMA10. Normal momentum: SMA20 and confirmed structural swing lows. Use independently supported references and completed candles; if current price already crossed reference, assess exit rather than manufacture valid stop. Exact momentum thresholds (reported RS 80/60 and two confirmations) and selection rules provisional.
- Assess momentum deterioration through RS weakness, heavy selling volume, moving-average/support loss, failed breakout and structure. Single weak signal should not automatically exit; use configurable confirmation logic. Preserve original actual-risk R basis.
- Holding-period review for positions beyond 4 weeks, but no automatic exit solely for duration.
- Earnings warnings and portfolio risk restrictions never disable protective management.

## Evaluation philosophy

Backtest the same strategy services that drive proposed trades. No bypass of mandatory gates to force trades. Model limit prices, next-session execution after daily decisions, partial/absent fills, stop gaps, transaction costs, and adverse unresolved OHLC event ordering. Label unverified historical datasets and research-only results. Do not optimize parameters against all data and call it out-of-sample performance. Target at least five years and multiple regimes when data permits; preliminary sample goals of 100 closed trades overall and 30 per tested entry strategy are not proof of profitability.
# Trader intelligence research (observation-only)

Publicly disclosed trader watchlists, setups, explicit trade announcements and commentary may be recorded as independent research observations. The initial registry includes Mark Minervini, Kristjan Kullamägi (Qullamaggie), Brian Shannon and William O’Neil as a historical methodology reference. Only legitimately accessible source material may be imported; gated or access-restricted content is out of scope.

Each record retains trader, source URL, source and retrieval timestamps, symbol/instrument, observation kind, signal type, explicitly stated prices, verification state and limitations. A watchlist or setup is not an executed trade. Missing entries, stops, targets, fills and returns remain missing. Publication availability must be verified before an observation can contribute to an as-of comparison. Reposts from one trader are deduplicated by underlying signal when that identity is known.

Comparisons report candidate overlap, distinct trader count, strategy-type agreement, publication lag, later price return, MFE/MAE and market regime. Price-path outcomes are not the external trader’s fills or returns and are not representative performance. Trader data does not affect baseline technical scoring, mandatory gates or execution. Baseline, overlap-rank and overlap-filter are available as research variants; their policy and use as a default are unapproved.
