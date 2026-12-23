# SwingTrader — decision register

**As of December 22, 2026.** This register distinguishes owner-approved rules, carried-forward requirements from implementation prompts, proposed research assumptions, and choices still open. A passing test or an implemented default does not validate a trading strategy.

Legend:
- **Approved:** explicitly accepted in conversation (including approved policy packages).
- **Established:** repeatedly carried in implementation prompts as project requirements; no new explicit approval inferred where the conversation lacks one.
- **Research:** proposed/implemented configurable hypotheses; select explicitly for simulations, never claim validated.
- **Open:** unresolved policy/data requirement; block operational authorization when mandatory.

## Approved direction

| Decision | Status / selected policy |
|---|---|
| Development | Approved: larger cohesive builds, test comprehensively at completion, narrow in on actual failures; ChatGPT architecture/review, Codex implementation. |
| Strategy | Approved direction: SEPA-inspired growth-stock swing strategy, 1–4 weeks; strict fundamentals; moderate liquidity and diversified holdings. |
| Environment | Approved: Python locally first, Git/VS Code, Alpaca paper execution eventually, Streamlit green-themed dashboard, Telegram notifications, cloud deployment later. |
| Automation | Approved: assisted automation first; eventually more automation if visibility and validation exist. Paper account initially, illustrative $10k. No live-order authorization. |
| Entry time | Approved: daily primary, intraday refinement where reliable; limit/stop-limit entry support considered; stop-market protective exits accepted. |
| Fundamentals | Approved: GAAP diluted EPS only, annual ROE using net income/average beginning-ending equity; unsuitable or missing data indeterminate. |
| Publication availability | Approved: actual public time; after-close or date-only data conservatively available next session for daily decisions. |
| Coverage | Approved: start domestic US SEC filers using US GAAP, exclude foreign/IFRS until mapped. |
| Providers | Approved: SEC EDGAR for filings, evaluate Finnhub for surprises, interchangeable providers; fail closed on unverified basis/time. Prefer free; would consider about $150/month only if eventually justified by value. No purchase authorized. |
| Cloud packaging | Approved infrastructure direction: package research-only runner and private read-only dashboard in separate containers, use runtime-injected secrets and persistent storage. Cloudflare Containers are preferred for evaluation, but deployment remains blocked until SQLite persistence is adapted and verified. This approval does not authorize resource creation, purchases or any broker execution. |
| Market regime | Approved: individual index price above SMA50/200, SMA50>SMA200 and both rising = favorable; price below SMA200 OR SMA50 below SMA200 and falling = unfavorable; other valid states mixed. |
| Overall regime | Approved: both SPX/NDX favorable + breadth >60% + VIX <20 + valid inputs = favorable; either unfavorable index = unfavorable; otherwise cautious if all mandatory inputs valid. VIX cannot trigger unfavorable alone. |
| Risk mapping | Approved within regime policy: favorable 0.50%, cautious 0.25%, unfavorable/indeterminate 0% of equity per new trade. |

**Risk clarification:** An earlier exploratory choice of 2.5% per-trade risk appears in the conversation. The later explicitly accepted regime mapping is the current intended sizing policy. The 2.5% daily loss limit in subsequent implementation prompts is a separate account-level restriction, not a per-trade size.

## Established target requirements (verify against actual code)

| Area | Requirement carried forward |
|---|---|
| Fundamentals | Quarterly EPS ≥25%, quarterly revenue ≥20%, annual EPS ≥25%, ROE ≥17%, EPS growth acceleration, two consecutive positive EPS/revenue growth quarters, ≥3 of latest 4 verified earnings beats. All seven pass. |
| Historical prices | Split-adjusted only, exclude dividends; metadata strict, unknown legacy series blocked. |
| Universe | NYSE/NASDAQ individual stocks, no ETF/leverage/OTC; $5 minimum price and $10m average daily dollar volume (configurable scanner settings). |
| Technical qualification | Eight Trend Template conditions; RS ≥80; complete technical score ≥75/100; no score overrides a hard gate. |
| RS | 3/6/12 month horizons; 50/30/20 weights; percentile 1–99; additional credit ≥90; industry-relative evidence soft. |
| VCP | 30% prior advance, 2–4 progressively tighter contractions; volume and pivot evidence. |
| Scoring | 20 trend / 20 RS / 25 VCP / 20 entry / 15 market. Missing inputs mean incomplete score. |
| Position count | Target 5–8, max 8 including pending entries, max 2 per industry; duplicate entries blocked. |
| Loss controls | 2.5% daily equity loss (session latch) and 10% high-water drawdown (manual-review latch). Both repeatedly specified in recent build prompts; verify owner's intent before changing these controls. |
| Earnings | No entry within five exchange trading sessions before earnings; missing schedule blocks; existing-position warnings 5 and 1 sessions; no auto-liquidation. |
| Profit management | Approximate thirds at 2R/3R/trailing; strong momentum SMA10, normal SMA20 and confirmed swing lows; no stop loosening; stop-market protection. |
| Risk execution | Confirmed fills only change inventory/cash; use costs and adverse slippage; whole shares by default until compatibility known. |
| Research targets | Five years if sufficient data, bull/bear/volatile conditions, dev/out-of-sample/walk-forward, ≥100 closed trades total and ≥30 per entry strategy as preliminary goals. |

## Explicit research parameters — not validated

| Parameter | Proposed / reported value |
|---|---|
| SMA50 and SMA200 slope lookbacks | 10 and 20 trading sessions |
| Breakout volume moderate / strong | ≥1.2× and ≥1.4× prior average daily volume (50-day); weak under 1.2× |
| Breakout maximum extension | 5% above pivot |
| Pullback maximum extension | 2% above recovery trigger |
| Pullback support distance | 1.5% |
| Pullback/recovery volume | ≤0.8× average during pullback; ≥1.0× recovery |
| Confirmed swing | Two candles left and two right; available only after right confirmation |
| Initial structural-stop buffer | 0.5× ATR14 |
| Momentum assessment | Reported RS thresholds 80/60; 2 confirmations; use explicit definitions and test |
| Cost/slippage | Configurable; $0.05/share was only a worked example, not a universal market estimate |
| Proposed aggregate portfolio risk | 3% of equity |
| Proposed aggregate capital exposure | 80% of equity |
| Proposed per-stock allocation | 20% of equity |
| Backtest execution | Next eligible session for daily signal; conservative adverse feasible OHLC ordering; no guaranteed touch fills; explicit liquidity/fees/slippage/expiry policy |

The aggregate 3%/80%/20% limits have **not** been explicitly approved for operational use. The owner may explicitly select them for a research run. Existing code reportedly requires complete policy and fails closed if missing. Do not silently install them as operational defaults. In a $10k research portfolio this corresponds to $300 combined planned risk, $8,000 aggregate deployed capital and $2,000 maximum individual allocation; cash, risk and capital limits apply independently.

## Open decisions and questions

- Reliable future earnings calendar and actual-vs-consensus historical EPS provenance. Finnhub mapping cannot count unknown-basis/publication-time records as verified beats. Decide whether an upgrade is worth cost only after evaluating access and coverage.
- Verified point-in-time listing history, delisted securities, instrument classification, industry/capitalization, issuer mappings, vendor revisions/corporate-action versions and benchmark/index access. Do not fabricate or assume present status historically.
- Confirm exact entry/market scoring subcomponent allocations, precise support/recovery and deterioration logic, minimum feasible reward-to-risk, stale/expiry horizons, market breadth coverage and historical index/VIX provider if current code lacks approved definitions.
- Costs, fill participation, spreads, partial fills, order activation/expiration and ambiguous intrabar sequencing: select documented research policies, not retrospective favorable assumptions.
- Fractional-share and order-type support to verify before any fractional-order authorization.
- Paper execution gating, persistent deployment architecture, operational monitoring and kill switch are not finalized. The opt-in research scheduler added below does not authorize broker automation. No live trading approval.
- Unconfirmed Git commits and current source state: see PROJECT_STATUS.md. Do not infer that a prior instruction to commit was executed.

When the owner approves a decision, record date, agreed value, scope (research/paper/operational), superseded value, and corresponding code/config/policy version. Never change approval status based solely on implementation convenience.
# Approved observation-only trader research (2026-12-22)

The owner approved recording and comparing legitimately accessible public trader observations as an independent research capability. It contributes zero to technical score, adds no mandatory qualification gate, never copies trades, and cannot change baseline proposals or execution. This capability is observation-only.

**Unapproved:** assigning any score weight, using trader overlap as a qualification filter, or making either variant the default. The baseline, overlap-rank and overlap-filter experiments may be evaluated independently; adoption requires owner approval and supporting research. External observations cannot be treated as a representative trader performance record.

## Prospective research workflow scope (2026-12-22)

## Owner-authorized opt-in research scheduling (2026-12-22)

The owner requested a configurable XNYS-aware daily research scheduler. Scheduling is approved only as a research process and remains opt-in through both `schedule.enabled=true` and the explicit `--schedule` command flag. It reuses the daily run's immutable scan persistence and unique date claim. This does not authorize broker execution or treating proposals as fills. Telegram notifications are research alerts only and are deduplicated in SQLite; ambiguous transport outcomes are not automatically replayed. Strategy qualification/risk policy is unchanged. Where IEX is selected, market-wide volume confirmation remains indeterminate. No provider subscription was authorized.

The owner requested preparation for low-cost cloud deployment. The container image and Docker Compose target the existing research workflow only. A one-shot scheduled invocation waits on the actual XNYS close and SIP availability delay, and the shared database claim remains authoritative across overlapping jobs. The SQLite online backup/restore commands preserve the existing dataset and research records. SQLite remains a single shared persistent file; application-level duplicate protections rely on that same storage. Cloudflare Container ephemeral disk, D1 and Durable Object SQLite are not accepted as persistence replacements without an implemented adapter and tests. R2 is reserved for backup objects only. The read-only dashboard must be private behind Cloudflare Access or equivalent. This is an infrastructure approval, not a trading-policy change or deployment authorization.
## Owner-approved proxy regime research configuration (2026-12-22)

The owner explicitly approved a separate `sip_proxy_research` configuration using verified historical SIP-feed SPY and QQQ as observational price proxies for SPX and NDX. It reuses the exact-index market-regime calculations and thresholds and retains mandatory verified VIX and complete eligible-universe breadth. Proxy results must be labeled in scans, persistence, backtests and reports. Exact-index remains a separate configuration; mixed or silent fallback is prohibited. Proxy use is research-only and does not change trade authorization policy.

IWM, RSP and configured sector ETFs are approved only as observation-only market references. They contribute zero technical points, add no mandatory gates and cannot authorize or block trades. Any future scoring/filter policy requires evaluation and explicit owner approval.

## Owner-approved prospective market-reference diagnostics (2026-12-22)

The owner requested an annualized 20-session realized SPY volatility measurement and SMA50/SMA200 participation for the currently verified eligible watchlist. Both are observation-only. The watchlist participation denominator and actual contributing/unavailable symbols must be displayed; it must never be called complete-market breadth or satisfy the mandatory market-regime breadth input. SPY realized volatility is not a VIX replacement. No scoring, qualification, or trade authorization changes are approved.

## Owner-approved exploratory component studies (2026-12-22)

Separate historical outcome studies of breakout/pullback, VCP confidence, RS percentile, SPY proxy trend, realized volatility and explicitly selected cohort participation are approved as research analysis. They use SIP split-adjusted candles and independent development/out-of-sample source simulations. They cannot set fundamental, earnings, classification, VIX, breadth or risk gates to PASS, authorize trades, or replace a complete strategy backtest. Current-watchlist cohorts must be marked as potentially survivorship-biased. No component-based scoring or filtering is approved.
