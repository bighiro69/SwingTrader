from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import time
from typing import Callable, Mapping, Sequence
from zoneinfo import ZoneInfo

import exchange_calendars as xcals

from swing_trader.analysis.market_regime import (BreadthObservation, IndexMarketCondition,
    MarketRegimeAssessment, MarketRegimeEngine, MarketRegimePolicy, Regime, VIXObservation)
from swing_trader.analysis.market_references import DEFAULT_SECTOR_ETFS, summarize_market_references
from swing_trader.analysis.pipeline import StockAnalysisPipeline
from swing_trader.config import Settings, get_settings
from swing_trader.data.alpaca_market_data import AlpacaMarketDataClient
from swing_trader.data.historical_bars import HistoricalDataConfiguration
from swing_trader.data.finnhub_calendar import EarningsCalendarBatch, FinnhubEarningsCalendarProvider
from swing_trader.data.forward_collection import ForwardSnapshotCollector
from swing_trader.data.sec_edgar import SECEDGARClient
from swing_trader.data.sec_reference import SECReferenceDataProvider
from swing_trader.fundamentals.models import CriterionStatus
from swing_trader.indicators import TechnicalIndicatorEngine
from swing_trader.risk.portfolio import PortfolioRiskAssessment, PortfolioRiskState, EarningsRecord
from swing_trader.risk.trade_construction import AccountSnapshot, EntryStrategy
from swing_trader.risk.workflow import CandidateTradeWorkflow, SQLiteTradeDecisionRepository
from swing_trader.screening.service import FundamentalScreeningService
from swing_trader.storage import (SQLiteAnalysisScanRepository, SQLiteDatabase,
    SQLiteFundamentalRepository, SQLiteHistoricalCandleRepository,
    SQLiteMarketRegimeRepository, SQLiteTraderIntelligenceRepository)
from swing_trader.storage.sqlite import DatasetConfigurationError
from swing_trader.trader_intelligence.models import InternalCandidate
from swing_trader.trader_intelligence.service import TraderIntelligenceService
from swing_trader.universe.alpaca import AlpacaAssetUniverseProvider
from swing_trader.universe.models import SecurityClassification

UTC = timezone.utc
NEW_YORK = ZoneInfo("America/New_York")


class DailyResearchError(RuntimeError):
    pass


class _SnapshottingAssetProvider:
    def __init__(self, provider, database_path: str):
        self.provider, self.database_path = provider, database_path

    def get_assets(self):
        batch = self.provider.get_assets()
        from swing_trader.storage.provider_snapshots import SQLiteProviderSnapshotRepository
        SQLiteProviderSnapshotRepository(self.database_path).persist("universe_current", "alpaca_assets",
            batch.retrieved_at, "CURRENT_FORWARD_SNAPSHOT", {"complete": batch.complete,
            "issues": batch.issues, "assets": [asdict(item) for item in batch.assets],
            "limitations": ["active directory only; no historical membership or delisted-security evidence"]})
        return batch


@dataclass(frozen=True)
class DailyResearchRun:
    session_date: date
    run_id: str
    scan_id: str
    scan_status: str
    candidates: int
    qualified: int
    proposals: int
    actionable_proposals: int
    trader_comparisons: int
    feed: str
    volume_coverage: str
    decision_available_at: datetime
    configured_delay_seconds: int
    issues: tuple[str, ...]
    rejection_summary: dict
    market_regime_configuration: str
    market_references: dict


@dataclass(frozen=True)
class SessionReadiness:
    session_date: date
    is_session: bool
    session_close: datetime | None
    ready: bool
    next_session: date
    reason: str


def session_readiness(now: datetime, *, delay: timedelta = timedelta(0), calendar=None) -> SessionReadiness:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    calendar = calendar or xcals.get_calendar("XNYS")
    local_date = now.astimezone(NEW_YORK).date()
    label = local_date.isoformat()
    is_session = calendar.is_session(label)
    if delay < timedelta(0):
        raise ValueError("delay must be nonnegative")
    if is_session:
        close = calendar.session_close(label).to_pydatetime().astimezone(UTC)
        earliest = close + delay
        if now.astimezone(UTC) >= earliest:
            next_label = calendar.next_session(label).date()
            return SessionReadiness(local_date, True, earliest, True, next_label,
                "XNYS close and configured data-availability delay have elapsed")
        return SessionReadiness(local_date, True, earliest, False, local_date,
            "configured XNYS close plus data-availability delay has not elapsed")
    next_label = calendar.date_to_session(label, direction="next").date()
    return SessionReadiness(local_date, False, None, False, next_label, "today is not an XNYS session")


class DailyRunRepository:
    """One durable run claim per XNYS date; a stale interrupted claim needs explicit recovery."""
    def __init__(self, database: SQLiteDatabase):
        self.database = database
        database.initialize()
        with database.transaction() as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS daily_research_runs (
                session_date TEXT PRIMARY KEY, run_id TEXT NOT NULL, status TEXT NOT NULL,
                started_at TEXT NOT NULL, updated_at TEXT NOT NULL, attempts INTEGER NOT NULL,
                payload TEXT, error_type TEXT)""")

    def claim(self, session_date: date, now: datetime, *, recover: bool = False,
              stale_after: timedelta = timedelta(hours=2)) -> str:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        key, timestamp = session_date.isoformat(), now.astimezone(UTC).isoformat()
        with self.database.transaction() as connection:
            row = connection.execute("SELECT * FROM daily_research_runs WHERE session_date=?", (key,)).fetchone()
            if row is None:
                run_id = f"daily-{key}"
                connection.execute("INSERT INTO daily_research_runs VALUES (?, ?, 'IN_PROGRESS', ?, ?, 1, NULL, NULL)",
                    (key, run_id, timestamp, timestamp))
                return run_id
            if row["status"] == "COMPLETE":
                raise DailyResearchError(f"daily research already completed for {key}")
            if row["status"] == "IN_PROGRESS":
                started = datetime.fromisoformat(row["updated_at"])
                if now.astimezone(UTC) - started < stale_after:
                    raise DailyResearchError(f"daily research is already in progress for {key}")
                if not recover:
                    raise DailyResearchError(f"stale run for {key}; use --recover to resume safely")
            elif row["status"] == "FAILED" and not recover:
                raise DailyResearchError(f"failed run for {key}; use --recover to retry")
            connection.execute("UPDATE daily_research_runs SET status='IN_PROGRESS', updated_at=?, attempts=attempts+1, error_type=NULL WHERE session_date=?",
                (timestamp, key))
            return row["run_id"]

    def complete(self, session_date: date, now: datetime, result: DailyResearchRun) -> None:
        payload = json.dumps(asdict(result), sort_keys=True, default=str)
        with self.database.transaction() as connection:
            connection.execute("UPDATE daily_research_runs SET status='COMPLETE', updated_at=?, payload=?, error_type=NULL WHERE session_date=? AND status='IN_PROGRESS'",
                (now.astimezone(UTC).isoformat(), payload, session_date.isoformat()))

    def fail(self, session_date: date, now: datetime, error: Exception) -> None:
        with self.database.transaction() as connection:
            connection.execute("UPDATE daily_research_runs SET status='FAILED', updated_at=?, error_type=? WHERE session_date=?",
                (now.astimezone(UTC).isoformat(), type(error).__name__, session_date.isoformat()))

    def latest(self) -> dict | None:
        with self.database.connection() as connection:
            row = connection.execute("SELECT * FROM daily_research_runs ORDER BY session_date DESC LIMIT 1").fetchone()
        return dict(row) if row else None


class DailyResearchRunner:
    """Read-only provider collection followed by the existing scanner and proposal workflow."""
    def __init__(self, database_path: str | Path, *, symbols: Sequence[str],
                 settings: Settings | None = None, now_provider: Callable[[], datetime] | None = None,
                 asset_provider=None, market_client=None, sec_reference=None,
                 sec_client=None, finnhub_calendar=None, feed: str | None = None,
                 market_regime_configuration: str = "exact_index",
                 sector_reference_symbols: Sequence[str] = DEFAULT_SECTOR_ETFS,
                 breadth_provider=None, vix_provider=None, progress_callback=None):
        normalized = tuple(dict.fromkeys(symbol.strip().upper() for symbol in symbols if symbol.strip()))
        maximum = (settings or get_settings()).research_max_symbols
        if not normalized or len(normalized) > maximum:
            raise ValueError(f"configure between 1 and {maximum} distinct symbols for bounded daily research")
        self.symbols = normalized
        self.settings = settings or get_settings()
        if feed is not None:
            from dataclasses import replace
            self.settings = replace(self.settings, alpaca_data_feed=feed.lower())
        if self.settings.alpaca_data_feed not in {"iex", "sip"}:
            raise ValueError("daily research feed must be iex or sip")
        if market_regime_configuration not in {"exact_index", "sip_proxy_research"}:
            raise ValueError("market_regime_configuration must be exact_index or sip_proxy_research")
        if market_regime_configuration == "sip_proxy_research" and self.settings.alpaca_data_feed != "sip":
            raise DatasetConfigurationError("SPY/QQQ proxy regime configuration requires an explicit SIP dataset")
        self.market_regime_configuration = market_regime_configuration
        self.sector_reference_symbols = tuple(dict.fromkeys(item.strip().upper() for item in sector_reference_symbols))
        self.breadth_provider, self.vix_provider = breadth_provider, vix_provider
        self.progress_callback = progress_callback
        self._progress_started = time.monotonic()
        self.now_provider = now_provider or (lambda: datetime.now(UTC))
        self.database_path = str(Path(database_path).resolve())
        self.database = SQLiteDatabase(f"sqlite:///{self.database_path}")
        candle_configuration = HistoricalDataConfiguration(feed=self.settings.alpaca_data_feed,
            availability_delay_seconds=self.settings.alpaca_sip_delay_minutes * 60
                if self.settings.alpaca_data_feed == "sip" else 0)
        # The daily-run table also initializes the shared schema. Initialize the
        # database with the selected candle feed first so the generic repository
        # cannot seed IEX metadata from process-wide settings before SIP is bound.
        self.database.initialize(candle_configuration)
        self.candles = SQLiteHistoricalCandleRepository(self.database, candle_configuration)
        stored_configuration = self.candles.get_dataset_metadata()
        if stored_configuration is None or (
            stored_configuration.provider, stored_configuration.feed,
            stored_configuration.adjustment, stored_configuration.timeframe
        ) != (
            candle_configuration.provider, candle_configuration.feed,
            candle_configuration.adjustment, candle_configuration.timeframe
        ):
            raise DatasetConfigurationError(
                "Daily research feed does not match existing candle database metadata; "
                "use a database initialized for the selected feed. Existing metadata was preserved."
            )
        self.runs = DailyRunRepository(self.database)
        self.fundamentals = SQLiteFundamentalRepository(self.database)
        self.scans = SQLiteAnalysisScanRepository(self.database)
        self.decisions = SQLiteTradeDecisionRepository(self.database)
        self.regimes = SQLiteMarketRegimeRepository(self.database)
        self.asset_provider = asset_provider
        self.market_client = market_client
        self.sec_reference = sec_reference
        self.sec_client = sec_client
        self.finnhub_calendar = finnhub_calendar

    def run(self, *, recover: bool = False) -> DailyResearchRun:
        now = self.now_provider()
        delay = (timedelta(minutes=self.settings.alpaca_sip_delay_minutes)
            if self.settings.alpaca_data_feed == "sip" else timedelta(0))
        readiness = session_readiness(now, delay=delay)
        if not readiness.ready:
            raise DailyResearchError(f"daily scan is not ready: {readiness.reason}; next eligible session {readiness.next_session}")
        day = readiness.session_date
        run_id = self.runs.claim(day, now, recover=recover)
        try:
            return self._run_claimed(day, run_id, now)
        except KeyboardInterrupt:
            self.runs.fail(day, self.now_provider(), RuntimeError("daily scan interrupted during shutdown"))
            raise
        except Exception as exc:
            self.runs.fail(day, self.now_provider(), exc)
            try:
                from swing_trader.notifications import SQLiteNotificationRepository, TelegramNotifier
                TelegramNotifier(self.settings.telegram_bot_token, self.settings.telegram_chat_id).notify(
                    SQLiteNotificationRepository(self.database_path), event_type="system_error",
                    event_key=f"{day.isoformat()}:{type(exc).__name__}",
                    text=f"SwingTrader research scan failed for {day}: {type(exc).__name__}. Inspect local logs and dashboard health.",
                    at=self.now_provider())
            except Exception:
                pass
            raise

    def _run_claimed(self, day: date, run_id: str, now: datetime) -> DailyResearchRun:
        self._progress_started = time.monotonic()
        issues: list[str] = []
        settings = self.settings
        delay = (timedelta(minutes=settings.alpaca_sip_delay_minutes)
            if settings.alpaca_data_feed == "sip" else timedelta(0))
        try:
            if self.asset_provider is None and settings.alpaca_api_key and settings.alpaca_api_secret:
                self.asset_provider = AlpacaAssetUniverseProvider(settings)
            if self.market_client is None and settings.alpaca_api_key and settings.alpaca_api_secret:
                self.market_client = AlpacaMarketDataClient(settings)
        except Exception as exc:
            issues.append(f"Alpaca provider unavailable ({type(exc).__name__})")
        if self.sec_reference is None and settings.sec_user_agent:
            try: self.sec_reference = SECReferenceDataProvider(settings)
            except Exception as exc: issues.append(f"SEC reference provider unavailable ({type(exc).__name__})")
        if self.sec_client is None and settings.sec_user_agent:
            try: self.sec_client = SECEDGARClient(settings)
            except Exception as exc: issues.append(f"SEC filing provider unavailable ({type(exc).__name__})")
        if self.finnhub_calendar is None and settings.finnhub_api_key:
            self.finnhub_calendar = FinnhubEarningsCalendarProvider(settings)

        map_batch = None
        if self.sec_reference:
            try:
                from swing_trader.storage.provider_snapshots import SQLiteProviderSnapshotRepository
                snapshots = SQLiteProviderSnapshotRepository(self.database_path)
                cached = snapshots.latest("ticker_cik_current", as_of=now)
                requested = set(self.symbols)
                cached_rows = (cached.payload.get("mappings", []) if cached and
                    now - cached.retrieved_at <= timedelta(days=7) and cached.payload.get("complete") else [])
                cached_by_symbol = {item.get("ticker", "").upper(): item for item in cached_rows}
                if requested and requested <= set(cached_by_symbol):
                    mappings = tuple(CurrentTickerMapping(item["ticker"], item["cik"], item["company_name"],
                        item.get("exchange"), item.get("provider", "sec_edgar"), item["source_id"], cached.retrieved_at)
                        for item in (cached_by_symbol[symbol] for symbol in self.symbols))
                    map_batch = CurrentTickerMapBatch(mappings, cached.retrieved_at, cached.snapshot_id, True)
                    issues.append("SEC ticker map reused from a complete snapshot no older than seven days")
                else:
                    map_batch = self.sec_reference.get_current_ticker_map(symbols=self.symbols)
                    snapshots.persist("ticker_cik_current", "sec_edgar", map_batch.retrieved_at,
                        "CURRENT_FORWARD_SNAPSHOT", {"complete": map_batch.complete,
                        "mappings": [asdict(item) for item in map_batch.mappings], "issues": map_batch.issues})
            except Exception as exc: issues.append(f"SEC current mapping unavailable ({type(exc).__name__})")

        map_by_symbol = {item.ticker: item for item in map_batch.mappings} if map_batch else {}
        identifiers, classifications = {}, {}
        for position, symbol in enumerate(self.symbols, 1):
            item = map_by_symbol.get(symbol)
            if item is None:
                self._progress("fundamentals", position, "SEC", "skipped", f"{symbol}: no verified CIK mapping")
                continue
            from swing_trader.analysis.models import CompanyIdentifier
            identifiers[symbol] = CompanyIdentifier(symbol, item.cik, item.provider, item.source_id, item.available_at)
            if self.sec_reference:
                try:
                    profile = self.sec_reference.get_current_company_profile(item.cik)
                    classifications[symbol] = SecurityClassification(symbol, None, None, None, None,
                        profile.sic_description, provider=profile.provider, source_id=profile.source_id,
                        available_at=profile.available_at)
                    from swing_trader.storage.provider_snapshots import SQLiteProviderSnapshotRepository
                    SQLiteProviderSnapshotRepository(self.database_path).persist("security_classification_current",
                        "sec_edgar_submissions", profile.available_at, "CURRENT_FORWARD_SNAPSHOT",
                        {"symbol": symbol, "cik": profile.cik, "sic_code": profile.sic_code,
                         "sic_description": profile.sic_description,
                         "limitations": ["SIC is current issuer text; security class, ETF status and historical industry are not established"]})
                except Exception as exc: issues.append(f"SEC current classification detail unavailable for {symbol} ({type(exc).__name__})")
            if self.sec_client:
                try:
                    cached_payloads = self.fundamentals.get_payloads(item.cik)
                    newest_payload = max((payload.retrieved_at for payload in cached_payloads), default=None)
                    if newest_payload is None or now - newest_payload > timedelta(hours=20):
                        self.fundamentals.persist_company_data(self.sec_client.get_company_data(item.cik))
                except Exception as exc:
                    issues.append(f"SEC fundamentals unavailable for {symbol} ({type(exc).__name__}: {exc})")
                    self._progress("fundamentals", position, "SEC", "error", f"{symbol}: {type(exc).__name__}: {exc}")
                else:
                    self._progress("fundamentals", position, "SEC", "complete", symbol)

        if settings.finnhub_api_key:
            try:
                from swing_trader.data.finnhub_security_reference import FinnhubSecurityReferenceProvider
                from swing_trader.storage.provider_snapshots import SQLiteProviderSnapshotRepository
                snapshots = SQLiteProviderSnapshotRepository(self.database_path)
                cached = snapshots.latest("security_type_current", as_of=now)
                cached_rows = cached.payload.get("classifications", []) if cached and cached.payload.get("complete") \
                    and now - cached.retrieved_at <= timedelta(days=7) else []
                if cached_rows and {row.get("symbol", "").upper() for row in cached_rows} == set(self.symbols):
                    class_at = cached.retrieved_at
                    class_batch = {row["symbol"].upper(): SecurityClassification(row["symbol"],
                        row.get("individual_stock"), row.get("is_etf"), row.get("is_otc"),
                        row.get("is_leveraged"), row.get("industry"), provider=row.get("provider"),
                        source_id=row.get("source_id"), available_at=class_at) for row in cached_rows}
                    class_digest = cached.snapshot_id
                    issues.append("Finnhub current security types reused from a complete snapshot no older than seven days")
                else:
                    class_batch, class_at, class_digest = FinnhubSecurityReferenceProvider(settings).get_classifications(self.symbols)
                for symbol, classification in class_batch.items():
                    prior = classifications.get(symbol)
                    if prior and prior.industry:
                        from dataclasses import replace
                        classification = replace(classification, industry=prior.industry)
                    classifications[symbol] = classification
                if not (cached_rows and {row.get("symbol", "").upper() for row in cached_rows} == set(self.symbols)):
                    snapshots.persist("security_type_current",
                    "finnhub_stock_symbol", class_at, "CURRENT_FORWARD_SNAPSHOT", {
                        "complete": set(class_batch) == set(self.symbols), "payload_hash": class_digest,
                        "classifications": [asdict(item) for item in class_batch.values()],
                        "limitations": ["Current US symbol type only; not historical classification or membership"]})
            except Exception as exc:
                issues.append(f"Finnhub current security-type directory unavailable ({type(exc).__name__})")

        finnhub = None
        if settings.finnhub_api_key:
            from swing_trader.data.finnhub_earnings import FinnhubEarningsProvider
            try: finnhub = FinnhubEarningsProvider(settings)
            except Exception as exc: issues.append(f"Finnhub surprise provider unavailable ({type(exc).__name__})")
        screening = FundamentalScreeningService(self.fundamentals, earnings_provider=finnhub)
        if finnhub:
            for position, symbol in enumerate(self.symbols, 1):
                try:
                    current = self.fundamentals.get_earnings_surprises(symbol, now, limit=4)
                    newest = max((item.retrieved_at for item in current), default=None)
                    if newest is None or now - newest > timedelta(hours=20):
                        screening.refresh_earnings_surprises(symbol)
                except Exception as exc:
                    issues.append(f"Finnhub earnings surprises unavailable for {symbol} ({type(exc).__name__}: {exc})")
                    self._progress("earnings", position, "Finnhub", "error", f"{symbol}: {type(exc).__name__}: {exc}")
                else:
                    self._progress("earnings", position, "Finnhub", "complete", symbol)

        calendar_batch: EarningsCalendarBatch | None = None
        earnings: tuple[EarningsRecord, ...] = ()
        if self.finnhub_calendar:
            try:
                # Finnhub's free forward-calendar allowance is approximately one
                # month. Do not request beyond that published window and call it
                # complete; returned events remain warnings unless their schedule
                # evidence passes the existing earnings gate.
                end = day + timedelta(days=30)
                from swing_trader.storage.provider_snapshots import SQLiteProviderSnapshotRepository
                snapshots = SQLiteProviderSnapshotRepository(self.database_path)
                cached = snapshots.latest("earnings_calendar", as_of=now)
                if (cached and now - cached.retrieved_at <= timedelta(hours=6)
                        and cached.coverage_scope == "CURRENT_FORWARD_SNAPSHOT"
                        and cached.payload.get("requested_start") == day.isoformat()
                        and cached.payload.get("requested_end") == end.isoformat()
                        and cached.payload.get("complete")):
                    from swing_trader.data.finnhub_calendar import EarningsCalendarEvent
                    events = tuple(EarningsCalendarEvent(item["symbol"], date.fromisoformat(item["session_date"]),
                        item["timing"], item.get("fiscal_year"), item.get("fiscal_quarter"), item["source"],
                        item["source_id"], datetime.fromisoformat(item["snapshot_available_at"]),
                        datetime.fromisoformat(item["retrieval_timestamp"]), item.get("schedule_timestamp_verified", False))
                        for item in cached.payload.get("events", []))
                    calendar_batch = EarningsCalendarBatch(events, day, end, cached.retrieved_at,
                        cached.snapshot_id, "finnhub", cached.coverage_scope, True)
                    issues.append("Finnhub calendar reused from an exact-window snapshot no older than six hours")
                else:
                    calendar_batch = self.finnhub_calendar.get_calendar(day, end)
                    snapshots.persist("earnings_calendar", "finnhub", calendar_batch.retrieved_at,
                        calendar_batch.coverage_scope,
                        {"complete": calendar_batch.complete, "requested_start": day.isoformat(),
                         "requested_end": end.isoformat(), "events": [asdict(item) for item in calendar_batch.events],
                         "issues": calendar_batch.issues, "publication_timestamp_verified": False})
                if calendar_batch.complete:
                    earnings = tuple(EarningsRecord(item.symbol, item.session_date, item.timing.upper(),
                        item.source, item.source_id, True) for item in calendar_batch.events)
            except Exception as exc: issues.append(f"Finnhub future earnings calendar unavailable ({type(exc).__name__})")

        if self.asset_provider is None:
            issues.append("Alpaca active asset directory unavailable; universe listing checks are indeterminate")
        asset_provider = (_SnapshottingAssetProvider(self.asset_provider, self.database_path)
            if self.asset_provider is not None else None)
        decision_observed_at = self.now_provider()
        if decision_observed_at.tzinfo is None or decision_observed_at.utcoffset() is None:
            raise ValueError("daily research clock must return a timezone-aware timestamp")
        decision_observed_at = decision_observed_at.astimezone(UTC)
        # Provider retrieval is the earliest defensible prospective availability
        # for fresh snapshots. Do not let a fixed/test clock predate collected data.
        collected_times = []
        if map_batch is not None:
            collected_times.append(map_batch.retrieved_at)
        if calendar_batch is not None:
            collected_times.append(calendar_batch.retrieved_at)
        collected_times.extend(item.available_at for item in classifications.values()
            if item.available_at is not None)
        if collected_times:
            decision_observed_at = max(decision_observed_at,
                *(item.astimezone(UTC) for item in collected_times))
        data_reference_symbols = tuple(dict.fromkeys(("QQQ", "IWM", "RSP", *self.sector_reference_symbols)))
        regime_policy = MarketRegimePolicy(reference_configuration=self.market_regime_configuration)
        proxy_indices = ()
        if self.market_regime_configuration == "sip_proxy_research":
            if self.market_client is not None:
                needed = ("SPY", "QQQ", "IWM", "RSP", *self.sector_reference_symbols)
                start = day - timedelta(days=400)
                missing = tuple(symbol for symbol in dict.fromkeys(needed)
                    if self.candles.get_unstored_sessions(symbol, start, day))
                if missing:
                    retrieved = self.market_client.get_daily_bars(missing, start, day)
                    if retrieved.configuration.feed.lower() != "sip":
                        raise DatasetConfigurationError("proxy regime retrieval must explicitly return SIP data")
                    self.candles.persist_historical_result(retrieved, start, day,
                        source="market_regime_proxy_and_observations")
                    if retrieved.retrieved_at and retrieved.retrieved_at > decision_observed_at:
                        decision_observed_at = retrieved.retrieved_at.astimezone(UTC)
            proxy_indices = _proxy_index_conditions(self.candles, day,
                slope_50_lookback_sessions=regime_policy.slope_50_lookback_sessions,
                slope_200_lookback_sessions=regime_policy.slope_200_lookback_sessions)
        breadth = self.breadth_provider(decision_observed_at) if self.breadth_provider else None
        vix = self.vix_provider(decision_observed_at) if self.vix_provider else None
        regime = MarketRegimeEngine(regime_policy).assess(decision_observed_at, proxy_indices, breadth, vix)
        self.regimes.persist(regime)
        pipeline = StockAnalysisPipeline(asset_provider, self.candles, self.scans,
            market_data_client=self.market_client, fundamental_screening=screening,
            now_provider=lambda: decision_observed_at)
        # No explicit historical as_of is supplied: the prospective scanner advances
        # availability to the asset snapshot and any candles it retrieves during scan.
        self._progress("scan", 0, "Alpaca/strategy", "running", "scanner, qualification, ranking and proposal workflow")
        scan = pipeline.scan(watchlist=self.symbols, observed_at=decision_observed_at,
            market_session_cutoff=day, classifications=classifications,
            company_identifiers=identifiers, market_regime_assessment=regime,
            additional_data_symbols=data_reference_symbols)
        self._progress("scan", len(self.symbols), "Alpaca/strategy", "complete",
            f"{len(scan.candidates)} evaluations; {sum(item.status.value == 'QUALIFIED' for item in scan.candidates)} qualified")
        now = scan.as_of
        reference_report = summarize_market_references(scan.input_bars, as_of=day,
            feed=scan.dataset_feed, sector_symbols=self.sector_reference_symbols,
            eligible_watchlist_symbols=tuple(item.symbol for item in scan.candidates
                if getattr(getattr(item.universe, "status", None), "value", None) == "PASS"))
        from swing_trader.storage.provider_snapshots import SQLiteProviderSnapshotRepository
        SQLiteProviderSnapshotRepository(self.database_path).persist("market_reference_observations",
            "alpaca_stock_bars", now, "PROSPECTIVE_OBSERVATION_ONLY", asdict(reference_report))

        state = PortfolioRiskState(day, Decimal("10000"), Decimal("10000"))
        portfolio = PortfolioRiskAssessment(state, True, True, True,
            ("PORTFOLIO_POLICY_OR_DATA_INCOMPLETE",), False, Decimal("0"), Decimal("0"), None, None)
        account = AccountSnapshot(now, Decimal("10000"), Decimal("10000"), 0, 0, (), False)
        workflow = CandidateTradeWorkflow(self.scans, self.decisions)
        indicator_batch = TechnicalIndicatorEngine(self.candles,
            now_provider=lambda: now).calculate(self.symbols, as_of=day, availability_as_of=now)
        proposal_count = actionable = 0
        for candidate in scan.candidates:
            indicator = indicator_batch.results.get(candidate.symbol)
            has_consolidated = (scan.dataset_feed.lower() == "sip" and any(
                bar.symbol.upper() == candidate.symbol.upper()
                and bar.timestamp.astimezone(NEW_YORK).date() == day
                for bar in scan.input_bars))
            avg_volume = (Decimal(str(indicator.average_daily_volume_50.value))
                if has_consolidated and indicator and indicator.average_daily_volume_50.value is not None else None)
            atr = (Decimal(str(indicator.atr_14.value))
                if indicator and indicator.atr_14.value is not None else None)
            sma10 = (Decimal(str(indicator.sma[10].value))
                if indicator and indicator.sma[10].value is not None else None)
            sma20 = (Decimal(str(indicator.sma[20].value))
                if indicator and indicator.sma[20].value is not None else None)
            volume_note = ("IEX volume is exchange-specific and incomplete for market-wide volume confirmation"
                if not has_consolidated else "SIP selected; consolidated volume used, entitlement is based on successful response")
            result = workflow.propose(scan, candidate, regime=regime, account=account,
                earnings=earnings, portfolio=portfolio, strategy=EntryStrategy.BREAKOUT,
                average_volume_50=avg_volume, atr_14=atr, sma10=sma10, sma20=sma20,
                data_quality_clear=has_consolidated, data_quality_note=volume_note)
            proposal_count += 1
            actionable += int(result.proposal.actionable)
            self.decisions.append("research_context", candidate.symbol, scan.scan_id, now,
                {"feed": settings.alpaca_data_feed,
                 "volume_coverage": ("IEX is exchange-specific and incomplete" if settings.alpaca_data_feed == "iex"
                    else "valid SIP session bars retrieved" if has_consolidated
                    else "no valid SIP session bar for this symbol; volume gate indeterminate"),
                 "data_available_at": now.astimezone(UTC).isoformat(),
                 "configured_delay_seconds": int(delay.total_seconds()),
                 "market_regime": f"{regime.classification.value}: {regime.reference_configuration}; "
                    f"breadth={regime.breadth_status}; VIX={regime.vix_status}; research_only={regime.research_only}"})

        # Append market-path observations for earlier actionable proposals. These do
        # not imply a fill or a simulated position; only the historical backtester
        # models order activation and fills.
        bars_by_symbol: dict[str, list] = {}
        for bar in scan.input_bars:
            bars_by_symbol.setdefault(bar.symbol.upper(), []).append(bar)
        for row in self.decisions.find():
            if row["kind"] != "proposal" or row["decided_at"][:10] >= day.isoformat():
                continue
            doc = json.loads(row["payload"])
            proposed = doc.get("proposal", {})
            entry = proposed.get("entry")
            if not proposed.get("actionable") or entry is None:
                continue
            entry_at = datetime.fromisoformat(row["decided_at"])
            path = [bar for bar in bars_by_symbol.get(row["symbol"].upper(), ())
                if bar.timestamp > entry_at and bar.timestamp.astimezone(NEW_YORK).date() <= day]
            if not path:
                continue
            price = Decimal(str(path[-1].close))
            start_price = Decimal(str(entry))
            self.decisions.append("outcome", row["symbol"], row["scan_id"], now,
                {"origin_proposal_id": row["id"], "anchor": str(start_price),
                 "observed_close": str(price),
                 "market_path_return_pct": str((price / start_price - 1) * 100),
                 "maximum_favorable_excursion_pct": str((max(Decimal(str(bar.high)) for bar in path) / start_price - 1) * 100),
                 "maximum_adverse_excursion_pct": str((min(Decimal(str(bar.low)) for bar in path) / start_price - 1) * 100),
                 "sessions_observed": len(path), "is_fill_or_trader_return": False})

        comparisons_count = 0
        try:
            intel_repo = SQLiteTraderIntelligenceRepository(self.database)
            external = intel_repo.get_observations()
            internal = tuple(InternalCandidate(f"{scan.scan_id}:{item.symbol}", item.symbol,
                "BREAKOUT", scan.as_of, regime.classification.value,
                Decimal(str(next((bar.close for bar in reversed(scan.input_bars) if bar.symbol.upper() == item.symbol), 0)))
                if any(bar.symbol.upper() == item.symbol for bar in scan.input_bars) else Decimal("1"))
                for item in scan.candidates)
            comparisons, _ = TraderIntelligenceService().compare(run_id=run_id, candidates=internal,
                observations=external, bars_by_symbol=bars_by_symbol)
            intel_repo.persist_comparisons(comparisons)
            comparisons_count = len(comparisons)
        except Exception as exc: issues.append(f"Trader comparison unavailable ({type(exc).__name__})")

        sip_symbols = sorted({bar.symbol.upper() for bar in scan.input_bars
            if bar.timestamp.astimezone(NEW_YORK).date() == day})
        volume_coverage = ("IEX; exchange-specific, not consolidated; volume-based entry confirmation blocked"
            if settings.alpaca_data_feed == "iex" else
            "SIP consolidated session bars retrieved: " + ", ".join(sip_symbols) if sip_symbols else
            "SIP selected but no valid consolidated session bars retrieved; volume confirmation blocked")
        if settings.alpaca_data_feed == "iex":
            issues.append("IEX volume omits other venues and cannot confirm consolidated-market breakout volume")
        rejection_summary = _aggregate_rejections(scan.candidates)
        result = DailyResearchRun(day, run_id, scan.scan_id, scan.status.value, len(scan.candidates),
            sum(item.status.value == "QUALIFIED" for item in scan.candidates), proposal_count,
            actionable, comparisons_count, settings.alpaca_data_feed, volume_coverage,
            now.astimezone(UTC), int(delay.total_seconds()),
            tuple(dict.fromkeys((*issues, *scan.issues))), rejection_summary,
            self.market_regime_configuration, asdict(reference_report))
        self.runs.complete(day, self.now_provider(), result)
        self._notify_completed(result, scan.candidates, earnings, now)
        return result

    def _progress(self, phase: str, processed: int, provider: str, status: str, detail: str) -> None:
        if self.progress_callback is None:
            return
        event = {"phase": phase, "processed": processed, "total": len(self.symbols),
            "provider": provider, "status": status,
            "elapsed_seconds": round(time.monotonic() - self._progress_started, 1),
            "detail": detail}
        try:
            self.progress_callback(event)
        except Exception:
            # Progress is presentation only and must not interrupt a research scan.
            return

    def _notify_completed(self, result, candidates, earnings, at):
        from swing_trader.notifications import SQLiteNotificationRepository, TelegramNotifier
        repository = SQLiteNotificationRepository(self.database_path)
        notifier = TelegramNotifier(self.settings.telegram_bot_token, self.settings.telegram_chat_id)
        if not notifier.enabled:
            return
        notifier.notify(repository, event_type="scan_completed", event_key=result.run_id,
            text=f"SwingTrader research scan complete: {result.session_date}; {result.candidates} candidates, {result.qualified} qualified, {result.proposals} hypothetical proposals. Feed={result.feed}.", at=at)
        for candidate in candidates:
            if candidate.status.value == "QUALIFIED":
                notifier.notify(repository, event_type="qualified_candidate", event_key=f"{result.run_id}:{candidate.symbol}",
                    text=f"Qualified research candidate {candidate.symbol} on {result.session_date}. No order was placed.", at=at)
        for row in self.decisions.find():
            if row["kind"] == "proposal" and row["scan_id"] == result.scan_id:
                proposal = json.loads(row["payload"]).get("proposal", {})
                notifier.notify(repository, event_type="hypothetical_proposal", event_key=row["id"],
                    text=f"Hypothetical proposal {row['symbol']}: actionable={proposal.get('actionable', False)}; "
                         f"reasons={', '.join(proposal.get('reasons', []))}. No order was placed.", at=at)
                risk = [reason for reason in proposal.get("reasons", []) if "RISK" in str(reason).upper() or "PORTFOLIO" in str(reason).upper()]
                if risk:
                    notifier.notify(repository, event_type="risk_event", event_key=row["id"],
                        text=f"Risk controls blocked or restricted {row['symbol']}: {', '.join(risk)}", at=at)
        for event in earnings:
            if event.symbol in self.symbols and 0 <= (event.session_date - result.session_date).days <= 7:
                notifier.notify(repository, event_type="earnings_warning", event_key=f"{result.run_id}:{event.symbol}:{event.session_date}",
                    text=f"Earnings calendar observation: {event.symbol} listed for {event.session_date} ({event.timing}); schedule publication timestamp is unverified.", at=at)


def _aggregate_rejections(candidates) -> dict:
    strategy, missing = {}, {}
    by_symbol = {}
    for candidate in candidates:
        failed = tuple(getattr(candidate, "failed_requirements", ()))
        indeterminate = tuple(getattr(candidate, "indeterminate_requirements", ()))
        for gate in failed:
            strategy[gate] = strategy.get(gate, 0) + 1
        for gate in indeterminate:
            missing[gate] = missing.get(gate, 0) + 1
        if failed or indeterminate:
            by_symbol[candidate.symbol] = {"strategy_failures": list(failed), "missing_data_or_indeterminate": list(indeterminate)}
    return {"strategy_failure_counts": dict(sorted(strategy.items())),
        "missing_data_or_indeterminate_counts": dict(sorted(missing.items())), "by_symbol": by_symbol,
        "qualified": sum(candidate.status.value == "QUALIFIED" for candidate in candidates),
        "rejected": sum(candidate.status.value == "REJECTED" for candidate in candidates),
        "indeterminate": sum(candidate.status.value == "INDETERMINATE" for candidate in candidates)}


def _proxy_index_conditions(candles, session_date: date, *, slope_50_lookback_sessions: int = 10,
                            slope_200_lookback_sessions: int = 20) -> tuple[IndexMarketCondition, ...]:
    """Build SPY/QQQ index analogues only from SIP-bound, available daily candles."""
    configuration = candles.get_dataset_metadata()
    if configuration is None or configuration.feed.lower() != "sip":
        return ()
    if min(slope_50_lookback_sessions, slope_200_lookback_sessions) <= 0:
        return ()
    result = []
    for symbol in ("SPY", "QQQ"):
        rows = [bar for bar in candles.get_candles(symbol, end=session_date)
            if bar.timestamp.astimezone(NEW_YORK).date() <= session_date]
        rows.sort(key=lambda item: item.timestamp)
        required = max(50 + slope_50_lookback_sessions, 200 + slope_200_lookback_sessions)
        if len(rows) < required or rows[-1].timestamp.astimezone(NEW_YORK).date() != session_date:
            continue
        closes = [Decimal(str(item.close)) for item in rows]
        sma50 = sum(closes[-50:], Decimal("0")) / Decimal("50")
        prior50 = sum(closes[-50-slope_50_lookback_sessions:-slope_50_lookback_sessions], Decimal("0")) / Decimal("50")
        sma200 = sum(closes[-200:], Decimal("0")) / Decimal("200")
        prior200 = sum(closes[-200-slope_200_lookback_sessions:-slope_200_lookback_sessions], Decimal("0")) / Decimal("200")
        slope50 = (sma50 / prior50 - 1) * 100 if prior50 else Decimal("0")
        slope200 = (sma200 / prior200 - 1) * 100 if prior200 else Decimal("0")
        coverage = candles.get_coverage_records(symbol)
        retrieved_times = [item.source_retrieved_at for item in coverage
            if item.source_retrieved_at is not None and item.requested_end >= session_date]
        if not retrieved_times:
            continue
        available_at = max(retrieved_times)
        result.append(IndexMarketCondition(symbol, closes[-1], sma50, sma200, slope50, slope200,
            rows[-1].timestamp, "alpaca_sip_stock_bars", f"sip:{symbol}:{session_date.isoformat()}",
            available_at, True))
    return tuple(result)

