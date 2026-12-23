"""Preparation and readiness reporting for reproducible historical research datasets."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import hashlib
from pathlib import Path
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

import exchange_calendars as xcals

from swing_trader.config import Settings, get_settings
from swing_trader.data.alpaca_market_data import AlpacaMarketDataClient
from swing_trader.data.finnhub_earnings import FinnhubEarningsProvider
from swing_trader.data.historical_bars import (
    HistoricalBarsResult, HistoricalDataConfiguration, RetrievalStatus,
)
from swing_trader.data.sec_edgar import SECEDGARClient
from swing_trader.fundamentals.models import CriterionStatus
from swing_trader.screening.service import FundamentalScreeningService
from swing_trader.storage import SQLiteDatabase, SQLiteFundamentalRepository, SQLiteHistoricalCandleRepository
from swing_trader.universe.alpaca import AlpacaAssetUniverseProvider

UTC = timezone.utc
NEW_YORK = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class DatasetCheck:
    name: str
    status: str
    detail: str


@dataclass(frozen=True)
class DatasetManifest:
    schema_version: int
    dataset_id: str
    prepared_at: datetime
    requested_start: date
    requested_end: date
    candle_start: date
    candle_end: date
    symbols: tuple[str, ...]
    benchmark: str
    provider: str
    feed: str
    adjustment: str
    timeframe: str
    coverage: Mapping[str, Mapping[str, Any]]
    checks: tuple[DatasetCheck, ...]
    missing_inputs: tuple[str, ...]
    provenance_limitations: tuple[str, ...]
    strict_mode_suitable: bool
    research_mode_suitable: bool
    gate_blockers: Mapping[str, tuple[str, ...]]
    sources: Mapping[str, str]
    availability_coverage: Mapping[str, Mapping[str, Any]]
    generated_files: Mapping[str, str]
    content_hashes: Mapping[str, str]
    availability_delay_seconds: int = 0
    market_regime_configuration: str = "exact_index"
    reference_symbols: tuple[str, ...] = ()

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, default=str, sort_keys=True) + "\n"


class HistoricalDatasetPreparer:
    """Fetch/cache bounded provider data and report the exact missing research evidence.

    Ticker/CIK links and historical classifications are accepted only from a caller
    supplied, timestamped sidecar. Current Alpaca assets are recorded as a present-day
    directory snapshot and are never copied into historical session membership.
    """

    REQUIRED_GATES = (
        "historical_universe_membership", "security_classification", "ticker_to_cik",
        "fundamentals", "trend_template", "relative_strength", "technical_score",
        "market_regime_spx_ndx_breadth_vix", "earnings_calendar", "entry_signal",
        "portfolio_policy", "historical_data_quality",
    )

    def __init__(self, candle_repository: SQLiteHistoricalCandleRepository,
                 fundamental_repository: SQLiteFundamentalRepository,
                 *, settings: Settings | None = None,
                 market_client: AlpacaMarketDataClient | None = None,
                 sec_client: SECEDGARClient | None = None,
                 finnhub_provider: FinnhubEarningsProvider | None = None,
                 asset_provider: AlpacaAssetUniverseProvider | None = None,
                 market_regime_configuration: str = "exact_index",
                 reference_symbols: Sequence[str] = ()):
        self.candles = candle_repository
        self.fundamentals = fundamental_repository
        self.settings = settings or get_settings()
        self.market_client = market_client
        self.sec_client = sec_client
        self.finnhub_provider = finnhub_provider
        self.asset_provider = asset_provider
        if market_regime_configuration not in {"exact_index", "sip_proxy_research"}:
            raise ValueError("unsupported market regime configuration")
        self.market_regime_configuration = market_regime_configuration
        self.reference_symbols = tuple(dict.fromkeys(item.strip().upper() for item in reference_symbols))

    def prepare(self, *, symbols: Sequence[str], cik_by_symbol: Mapping[str, str],
                start: date, end: date, output_dir: str | Path,
                research_inputs: str | Path | None = None,
                refresh: bool = False, include_current_asset_snapshot: bool = False) -> DatasetManifest:
        if start > end:
            raise ValueError("start must be on or before end")
        normalized = tuple(dict.fromkeys(item.strip().upper() for item in symbols if item.strip()))
        if not normalized:
            raise ValueError("at least one stock symbol is required")
        if "SPY" in normalized:
            raise ValueError("SPY is added automatically as the benchmark")
        if self.market_regime_configuration == "sip_proxy_research" and self.settings.alpaca_data_feed != "sip":
            raise ValueError("SPY/QQQ proxy datasets require explicit SIP feed configuration")
        regime_refs = ("QQQ",) if self.market_regime_configuration == "sip_proxy_research" else ()
        all_symbols = tuple(dict.fromkeys((*normalized, "SPY", *regime_refs, *self.reference_symbols)))
        output = Path(output_dir)
        output.mkdir(parents=True, exist_ok=True)
        calendar = xcals.get_calendar("XNYS")
        sessions = calendar.sessions_in_range(start.isoformat(), end.isoformat())
        if not len(sessions):
            raise ValueError("requested range contains no XNYS sessions")
        # 300 prior sessions safely covers 252-session high/low and return inputs plus
        # indicator rolling windows. Keep request interval on XNYS session labels.
        first_session = sessions[0]
        warmup_label = calendar.sessions_window(first_session, -300)[0]
        candle_start, candle_end = warmup_label.date(), sessions[-1].date()

        checks: list[DatasetCheck] = []
        missing: list[str] = []
        limitations: list[str] = []
        gate_blockers: dict[str, tuple[str, ...]] = {}
        availability_coverage: dict[str, Mapping[str, Any]] = {}
        configuration = self.candles.get_dataset_metadata()
        if configuration is None:
            # New database metadata is initialized by repository construction.
            raise RuntimeError("candle repository has no dataset metadata")
        if configuration.adjustment != "split":
            raise ValueError("dataset preparation requires split-adjusted candles")
        if configuration.feed != self.settings.alpaca_data_feed:
            raise ValueError("dataset feed metadata does not match the configured feed; use a separate database for IEX and SIP")

        market_result: HistoricalBarsResult | None = None
        provider_error = None
        cache_complete = (not refresh and self._has_complete_cached_range(all_symbols,
            candle_start, candle_end))
        if cache_complete:
            checks.append(DatasetCheck("daily_candles", "CACHED",
                "Reused complete stored XNYS candle coverage; no Alpaca request made."))
        elif self.market_client is None:
            try:
                self.market_client = AlpacaMarketDataClient(self.settings)
            except Exception as exc:
                provider_error = type(exc).__name__
        if self.market_client is not None and not cache_complete:
            try:
                market_result = self._retrieve_candles(all_symbols, candle_start, candle_end, refresh)
                self.candles.persist_historical_result(market_result, candle_start, candle_end,
                    source=f"{configuration.provider}:{configuration.feed}:dataset-preparer")
                checks.append(DatasetCheck("daily_candles", market_result.status.value,
                    f"Prepared split-adjusted {configuration.feed} bars including 300-session warm-up."))
            except Exception as exc:
                checks.append(DatasetCheck("daily_candles", "FAIL", type(exc).__name__))
                missing.append("historical stock/SPY candles")
                provider_error = type(exc).__name__
        elif not cache_complete and self.market_client is None:
            checks.append(DatasetCheck("daily_candles", "INDETERMINATE",
                f"Alpaca market data unavailable ({provider_error or 'configuration missing'})."))
            missing.append("historical stock/SPY candles")

        coverage: dict[str, Mapping[str, Any]] = {}
        expected_sessions = {label.date() for label in sessions}
        asof = calendar.session_close(max(expected_sessions).isoformat()).to_pydatetime()
        for symbol in all_symbols:
            rows = self.candles.get_candles(symbol, candle_start, candle_end)
            dates = {row.timestamp.astimezone(UTC).date() for row in rows}
            target_dates = expected_sessions & dates
            absent = sorted(expected_sessions - dates)
            warm_dates = {label.date() for label in calendar.sessions_in_range(candle_start.isoformat(),
                (first_session.date() - timedelta(days=1)).isoformat())}
            warm_present = len(warm_dates & dates)
            coverage[symbol] = {"bars_total_including_warmup": len(rows),
                "target_sessions_expected": len(expected_sessions), "target_sessions_present": len(target_dates),
                "target_sessions_missing": [str(item) for item in absent],
                "warmup_sessions_expected": len(warm_dates), "warmup_sessions_present": warm_present,
                "first_bar": str(min(dates)) if dates else None, "last_bar": str(max(dates)) if dates else None}
            records = self.candles.get_coverage_records(symbol)
            latest_coverage = records[-1] if records else None
            availability_coverage[symbol] = {
                "provider_retrieved_at": (latest_coverage.source_retrieved_at.isoformat()
                    if latest_coverage and latest_coverage.source_retrieved_at else None),
                "locally_available_at": latest_coverage.recorded_at.isoformat() if latest_coverage else None,
                "configured_session_delay_seconds": (self.settings.alpaca_sip_delay_minutes * 60
                    if configuration.feed == "sip" else 0),
            }
            if absent:
                missing.append(f"{symbol} candles for {len(absent)} XNYS sessions")
            if warm_present < 200:
                limitations.append(f"{symbol}: only {warm_present}/{len(warm_dates)} warm-up sessions available; long-window technical gates may be indeterminate.")
        checks.append(DatasetCheck("candle_coverage", "PASS" if not any("candles for" in x for x in missing) else "INDETERMINATE",
            "Coverage counts are XNYS-session aligned; no missing sessions are imputed."))
        freshness_ok = all(coverage[symbol]["last_bar"] == str(max(expected_sessions))
            for symbol in all_symbols)
        checks.append(DatasetCheck("candle_freshness", "PASS" if freshness_ok else "INDETERMINATE",
            "Latest stored bar must match the final requested XNYS session; absent/stale sessions are not filled."))
        if not freshness_ok:
            missing.append("fresh stock/SPY candles through the final requested XNYS session")

        mapping_records = {key.strip().upper(): value for key, value in cik_by_symbol.items()}
        mapping = {symbol: (value.get("cik") if isinstance(value, dict) else value)
            for symbol, value in mapping_records.items()}
        first_close = calendar.session_close(min(expected_sessions).isoformat()).to_pydatetime()
        mapping_verified: dict[str, bool] = {}
        for symbol, value in mapping_records.items():
            if not isinstance(value, dict):
                mapping_verified[symbol] = False
                continue
            try:
                available = datetime.fromisoformat(value["available_at"])
                mapping_verified[symbol] = bool(value.get("provider") and value.get("source_id")
                    and available.tzinfo is not None and available.utcoffset() is not None
                    and available <= first_close)
            except (KeyError, TypeError, ValueError):
                mapping_verified[symbol] = False
        unknown_mapping = sorted(set(normalized) - mapping.keys())
        if unknown_mapping:
            missing.append("point-in-time ticker-to-CIK mapping for " + ", ".join(unknown_mapping))
        unverified_mapping = sorted(symbol for symbol in normalized
            if mapping.get(symbol) and not mapping_verified.get(symbol, False))
        if unverified_mapping:
            missing.append("provenance-bearing point-in-time ticker-to-CIK mapping for " + ", ".join(unverified_mapping))
        if mapping and self.sec_client is None:
            try:
                self.sec_client = SECEDGARClient(self.settings)
            except Exception as exc:
                limitations.append(f"SEC EDGAR provider unavailable ({type(exc).__name__}).")
        sec_results: dict[str, Any] = {}
        for symbol in normalized:
            cik = mapping.get(symbol)
            if not cik:
                gate_blockers[symbol] = ("ticker_to_cik", "fundamentals")
                continue
            repo_payloads = self.fundamentals.get_payloads(cik)
            if refresh or not repo_payloads:
                if self.sec_client is None:
                    sec_results[symbol] = "unavailable"
                else:
                    try:
                        data = self.sec_client.get_company_data(cik)
                        summary = self.fundamentals.persist_company_data(data)
                        sec_results[symbol] = {"complete": data.complete,
                            "observations": len(data.observations), "issues": len(data.issues),
                            "inserted_observations": summary.inserted_observations}
                    except Exception as exc:
                        sec_results[symbol] = {"error": type(exc).__name__}
            else:
                sec_results[symbol] = {"cached_payloads": len(repo_payloads),
                    "cached_observations": len(self.fundamentals.get_observations(cik,
                        asof))}
        if sec_results:
            checks.append(DatasetCheck("sec_fundamentals", "CACHED_OR_RETRIEVED",
                json.dumps(sec_results, sort_keys=True)))
        if any(value == "unavailable" or (isinstance(value, dict) and ("error" in value or value.get("complete") is False))
               for value in sec_results.values()) or unknown_mapping:
            missing.append("complete as-of SEC fundamental observations")

        finnhub_results: dict[str, Any] = {}
        if self.finnhub_provider is None:
            try:
                self.finnhub_provider = FinnhubEarningsProvider(self.settings)
            except Exception as exc:
                limitations.append(f"Finnhub provider unavailable ({type(exc).__name__}).")
        for symbol in normalized:
            cached = self.fundamentals.get_earnings_surprises(symbol,
                datetime.combine(end, datetime.max.time(), UTC), limit=4)
            if cached and not refresh:
                finnhub_results[symbol] = {"cached_observations": len(cached)}
            elif self.finnhub_provider is None:
                finnhub_results[symbol] = "unavailable"
            else:
                try:
                    batch = self.finnhub_provider.get_earnings_surprises(symbol, limit=4)
                    summary = self.fundamentals.persist_earnings_surprise_batch(batch)
                    finnhub_results[symbol] = {"observations": len(batch.observations),
                        "complete": batch.complete, "issues": len(batch.issues),
                        "inserted_observations": summary.inserted_observations}
                except Exception as exc:
                    finnhub_results[symbol] = {"error": type(exc).__name__}
        checks.append(DatasetCheck("finnhub_earnings_surprises", "CACHED_OR_RETRIEVED",
            json.dumps(finnhub_results, sort_keys=True)))
        missing.append("future point-in-time earnings calendar (Finnhub adapter only supplies historical surprises)")

        screening = FundamentalScreeningService(self.fundamentals)
        for symbol in normalized:
            cik = mapping.get(symbol)
            if not cik:
                gate_blockers[symbol] = tuple(dict.fromkeys((*gate_blockers.get(symbol, ()),
                    "ticker_to_cik", "fundamentals")))
                continue
            try:
                observations = self.fundamentals.get_observations(cik, asof)
                payloads = self.fundamentals.get_payloads(cik)
                surprises = self.fundamentals.get_earnings_surprises(symbol, asof, limit=4)
                available = [item.available_at for item in observations]
                retrieved = [item.retrieved_at for item in payloads]
                availability_coverage[symbol] = {**availability_coverage.get(symbol, {}),
                    "fundamental_observations_as_of": len(observations),
                    "earliest_fundamental_available_at": min(available).isoformat() if available else None,
                    "latest_fundamental_available_at": max(available).isoformat() if available else None,
                    "latest_sec_payload_retrieved_at": max(retrieved).isoformat() if retrieved else None,
                    "earnings_surprise_observations_as_of": len(surprises),
                    "earnings_surprises_with_pit_support": sum(item.point_in_time_supported for item in surprises),
                    "earnings_surprise_public_availability_known": sum(item.publicly_available_at is not None for item in surprises),
                }
                result = screening.screen_company(cik, symbol, asof, evaluated_at=asof)
                criterion_blocks = tuple(f"{item.name}:{item.status.value}" for item in result.criteria
                    if item.status is not CriterionStatus.PASS)
                mapping_block = ("ticker_to_cik:INDETERMINATE",) if not mapping_verified.get(symbol, False) else ()
                gate_blockers[symbol] = tuple(dict.fromkeys((*gate_blockers.get(symbol, ()),
                    *mapping_block, *criterion_blocks)))
            except Exception as exc:
                gate_blockers[symbol] = (f"fundamentals_screen:{type(exc).__name__}",)

        asset_snapshot_path = output / "current_asset_snapshot.json"
        if include_current_asset_snapshot:
            if self.asset_provider is None:
                try:
                    self.asset_provider = AlpacaAssetUniverseProvider(self.settings)
                except Exception as exc:
                    limitations.append(f"Alpaca current asset directory unavailable ({type(exc).__name__}); no historical membership inferred.")
            if self.asset_provider is not None:
                try:
                    batch = self.asset_provider.get_assets()
                    asset_snapshot_path.write_text(json.dumps({"retrieved_at": batch.retrieved_at.isoformat(),
                        "complete": batch.complete, "assets": [asdict(item) for item in batch.assets],
                        "issues": batch.issues}, indent=2, default=str) + "\n", encoding="utf-8")
                    limitations.append("Alpaca asset directory is a current snapshot only and was not used as historical universe membership.")
                except Exception as exc:
                    limitations.append(f"Alpaca current asset directory request failed ({type(exc).__name__}); no historical membership inferred.")

        supplied_sessions = self._validate_sidecar(research_inputs, start, end, normalized,
            market_regime_configuration=self.market_regime_configuration)
        regime_gate_name = ("market_regime_spy_qqq_proxy_breadth_vix" if
            self.market_regime_configuration == "sip_proxy_research" else
            "market_regime_spx_ndx_breadth_vix")
        if not supplied_sessions:
            for name in ("historical_universe_membership", "security_classification", regime_gate_name):
                missing.append(name)
        else:
            checks.append(DatasetCheck("historical_research_sidecar", "VALIDATED",
                f"{len(supplied_sessions)} session records passed structural and as-of checks."))
            missing.append("future earnings calendar")
            missing.append("historical universe membership unless explicitly timestamped and complete in sidecar")

        for symbol in normalized:
            blockers = list(gate_blockers.get(symbol, ()))
            if not supplied_sessions:
                blockers.extend(("historical_universe_membership:INDETERMINATE",
                    "security_classification:INDETERMINATE", "ticker_to_cik:INDETERMINATE",
                    "trend_template:NOT_EVALUATED", "relative_strength:NOT_EVALUATED",
                    "technical_score:NOT_EVALUATED", f"{regime_gate_name}:INDETERMINATE",
                    "earnings_calendar:INDETERMINATE", "entry_signal:NOT_EVALUATED",
                    "portfolio_policy:NOT_CONFIGURED"))
            elif not mapping.get(symbol):
                blockers.append("ticker_to_cik")
            if not coverage.get(symbol, {}).get("target_sessions_present"):
                blockers.append("historical_data_quality")
            gate_blockers[symbol] = tuple(dict.fromkeys(blockers))

        limitations.extend((
            "SEC current retrieval is not a versioned historical vendor snapshot; filing availability is preserved and screened as-of, but later corrections can change Company Facts history.",
            "Finnhub surprise history may lack verified EPS basis or public availability timestamps and cannot supply future earnings schedules.",
            "No historical classification provider or point-in-time ticker/CIK mapping source is configured.",
            ("SPY/QQQ are explicitly labeled research proxies; breadth and verified VIX remain mandatory." if
                self.market_regime_configuration == "sip_proxy_research" else
                "No exact SPX/NDX, breadth, or VIX historical provider adapter exists; proxy substitution is prohibited unless explicitly selected."),
        ))
        mandatory = tuple(dict.fromkeys(missing))
        blockers_exist = bool(mandatory) or any(gate_blockers.values())
        files = {"candles": "candles.json", "manifest": "manifest.json"}
        if asset_snapshot_path.exists():
            files["current_asset_snapshot"] = "current_asset_snapshot.json"
        if supplied_sessions:
            files["session_inputs"] = "session_inputs.json"
            (output / "session_inputs.json").write_text(json.dumps({"dataset": {
                "provider": configuration.provider, "feed": configuration.feed,
                "adjustment": configuration.adjustment, "timeframe": configuration.timeframe,
                "availability_delay_seconds": (self.settings.alpaca_sip_delay_minutes * 60
                    if configuration.feed == "sip" else 0)},
                "portfolio_policy": supplied_sessions.get("portfolio_policy", {}),
                "sessions": supplied_sessions["sessions"]}, indent=2, default=str) + "\n", encoding="utf-8")
        candles = self.candles.get_candles(all_symbols, candle_start, candle_end)
        (output / "candles.json").write_text(json.dumps([{"symbol": row.symbol,
            "timestamp": row.timestamp.isoformat(), "open": row.open, "high": row.high,
            "low": row.low, "close": row.close, "volume": row.volume, "vwap": row.vwap,
            "trade_count": row.trade_count} for row in candles], indent=2) + "\n", encoding="utf-8")
        content_hashes = {name: hashlib.sha256((output / name).read_bytes()).hexdigest()
            for name in files.values() if (output / name).exists()}
        manifest = DatasetManifest(1, f"{configuration.provider}-{configuration.feed}-{start}-{end}",
            datetime.now(UTC), start, end, candle_start, candle_end, normalized, "SPY",
            configuration.provider, configuration.feed, configuration.adjustment,
            configuration.timeframe, coverage, tuple(checks), tuple(dict.fromkeys(mandatory)),
            tuple(dict.fromkeys(limitations)), not blockers_exist,
            bool(candles) and bool(supplied_sessions), gate_blockers,
            {"daily_candles": f"{configuration.provider}/{configuration.feed} split-adjusted {configuration.timeframe}",
             "fundamentals": "SEC EDGAR submissions and Company Facts; cached append-only records",
             "earnings_surprises": "Finnhub stock/earnings endpoint when configured; point-in-time support reported per observation",
             "universe_identity_regime_earnings_calendar": "caller-supplied historical session sidecar only",
             "current_asset_snapshot": "Alpaca current directory, optional diagnostics only"},
            availability_coverage, files, content_hashes,
            (self.settings.alpaca_sip_delay_minutes * 60 if configuration.feed == "sip" else 0),
            self.market_regime_configuration, tuple(dict.fromkeys((*regime_refs, *self.reference_symbols))))
        (output / "manifest.json").write_text(manifest.to_json(), encoding="utf-8")
        return manifest

    def _has_complete_cached_range(self, symbols: Sequence[str], start: date, end: date) -> bool:
        expected = {item.date() for item in xcals.get_calendar("XNYS").sessions_in_range(
            start.isoformat(), end.isoformat())}
        for symbol in symbols:
            existing = {row.timestamp.astimezone(UTC).date()
                for row in self.candles.get_candles(symbol, start, end)}
            if not expected.issubset(existing):
                return False
        return True

    def _retrieve_candles(self, symbols: Sequence[str], start: date, end: date,
                          refresh: bool) -> HistoricalBarsResult:
        metadata = self.candles.get_dataset_metadata()
        if metadata is None or metadata.adjustment != "split":
            raise ValueError("stored candle adjustment is unknown or not split-adjusted")
        # Existing successful full-range retrievals are reused. Retry missing/failed
        # ranges only when --refresh is requested, keeping repeated preparation quiet.
        if not refresh:
            if self._has_complete_cached_range(symbols, start, end):
                from swing_trader.data.historical_bars import HistoricalBarsResult, SymbolBarsResult
                return HistoricalBarsResult(RetrievalStatus.SUCCESS,
                    {symbol: SymbolBarsResult(symbol, RetrievalStatus.SUCCESS,
                        bars=self.candles.get_candles(symbol, start, end), completeness_established=True)
                    for symbol in symbols}, configuration=HistoricalDataConfiguration(
                        metadata.provider, metadata.feed, metadata.adjustment, metadata.timeframe))
        return self.market_client.get_daily_bars(symbols, start, end)

    @staticmethod
    def _validate_sidecar(path: str | Path | None, start: date, end: date,
                          symbols: Sequence[str], *, market_regime_configuration: str = "exact_index") -> Mapping[str, Any] | None:
        if path is None:
            return None
        source = json.loads(Path(path).read_text(encoding="utf-8"))
        sessions = source.get("sessions")
        if not isinstance(sessions, list):
            raise ValueError("research sidecar must contain a sessions array")
        calendar = xcals.get_calendar("XNYS")
        expected = {item.date() for item in calendar.sessions_in_range(start.isoformat(), end.isoformat())}
        supplied = set()
        for record in sessions:
            day = date.fromisoformat(record["date"])
            if day not in expected or day in supplied:
                raise ValueError("sidecar session is outside the requested XNYS range or duplicated")
            supplied.add(day)
            regime = record.get("market_regime", {})
            declared_configuration = regime.get("reference_configuration")
            if market_regime_configuration == "sip_proxy_research" and declared_configuration != "sip_proxy_research":
                raise ValueError(f"{day}: proxy sidecar must explicitly declare reference_configuration=sip_proxy_research")
            if declared_configuration is not None and declared_configuration != market_regime_configuration:
                raise ValueError(f"{day}: sidecar market-regime configuration does not match the selected run configuration")
            index_rows = regime.get("indices", ())
            required_indices = {item.get("symbol") for item in index_rows}
            required = {"SPY", "QQQ"} if market_regime_configuration == "sip_proxy_research" else {"SPX", "NDX"}
            if not required.issubset(required_indices):
                if market_regime_configuration == "exact_index":
                    raise ValueError(f"{day}: exact SPX and NDX observations are required; ETF proxies are not accepted")
                raise ValueError(f"{day}: sip_proxy_research requires explicit SIP proxy references SPY and QQQ")
            close = calendar.session_close(day.isoformat()).to_pydatetime()
            for group, row in (("SPX/NDX", item) for item in index_rows):
                stamp = datetime.fromisoformat(row["observed_at"])
                if stamp.tzinfo is None or stamp.utcoffset() is None or stamp > close:
                    raise ValueError(f"{day}: {group} timestamp is unavailable at the session close")
                if stamp.astimezone(NEW_YORK).date() != day:
                    raise ValueError(f"{day}: {group} observation is stale or belongs to another session")
                if not row.get("source") or not row.get("source_id"):
                    raise ValueError(f"{day}: {group} is missing source provenance")
            for group, row in (("breadth", regime.get("breadth", {})), ("vix", regime.get("vix", {}))):
                stamp = datetime.fromisoformat(row["observed_at"])
                if stamp.tzinfo is None or stamp.utcoffset() is None or stamp > close:
                    raise ValueError(f"{day}: {group} timestamp is unavailable at the session close")
                if stamp.astimezone(NEW_YORK).date() != day:
                    raise ValueError(f"{day}: {group} observation is stale or belongs to another session")
                if not row.get("source") or not row.get("source_id"):
                    raise ValueError(f"{day}: {group} is missing source provenance")
                if row.get("availability_verified") is False:
                    raise ValueError(f"{day}: {group} publication availability is explicitly unverified")
            for row in index_rows:
                if row.get("availability_verified") is False:
                    raise ValueError(f"{day}: regime reference publication availability is explicitly unverified")
            member_symbols = set(record.get("watchlist", ()))
            if not set(symbols).issubset(member_symbols):
                raise ValueError(f"{day}: sidecar omits requested symbols from explicit session universe")
            if not record.get("universe_source") or not record.get("universe_source_id"):
                raise ValueError(f"{day}: historical universe membership lacks source provenance")
            universe_available = datetime.fromisoformat(record.get("universe_available_at", ""))
            if (universe_available.tzinfo is None or universe_available.utcoffset() is None
                    or universe_available > close):
                raise ValueError(f"{day}: historical universe membership was unavailable at the session close")
            asset_rows = record.get("assets", ())
            assets = {item.get("symbol") for item in asset_rows}
            if not member_symbols.issubset(assets):
                raise ValueError(f"{day}: every historical watchlist member must have an as-of asset record")
            for item in asset_rows:
                stamp = datetime.fromisoformat(item.get("retrieved_at", ""))
                if stamp.tzinfo is None or stamp.utcoffset() is None or stamp > close:
                    raise ValueError(f"{day}: asset directory record is stale or was retrieved after the session close")
            classification_symbols = {item.get("symbol") for item in record.get("classifications", ())}
            identity_symbols = {item.get("symbol") for item in record.get("company_identifiers", ())}
            if not member_symbols.issubset(classification_symbols):
                raise ValueError(f"{day}: historical security classification is missing for a watchlist member")
            if not member_symbols.issubset(identity_symbols):
                raise ValueError(f"{day}: point-in-time ticker-to-CIK mapping is missing for a watchlist member")
            for item in (*record.get("classifications", ()), *record.get("company_identifiers", ())):
                stamp = datetime.fromisoformat(item.get("available_at", ""))
                if stamp.tzinfo is None or stamp.utcoffset() is None or stamp > close:
                    raise ValueError(f"{day}: sidecar contains unavailable or timezone-naive security evidence")
                if not item.get("provider") or not item.get("source_id"):
                    raise ValueError(f"{day}: security evidence is missing provider provenance")
            for item in record.get("earnings", ()):
                if not item.get("reliable") or not item.get("source") or not item.get("source_id"):
                    raise ValueError(f"{day}: earnings record is not reliable or provenance-bearing")
            if record.get("earnings_calendar_complete") is not True:
                raise ValueError(f"{day}: point-in-time earnings calendar completeness is unverified")
            earnings_available = datetime.fromisoformat(record.get("earnings_calendar_available_at", ""))
            if (earnings_available.tzinfo is None or earnings_available.utcoffset() is None
                    or earnings_available > close or not record.get("earnings_calendar_source_id")):
                raise ValueError(f"{day}: earnings schedule was unavailable or lacks provenance at the session close")
        if supplied != expected:
            raise ValueError("sidecar must contain exactly one record for every requested XNYS session")
        portfolio = source.get("portfolio_policy", {})
        required_limits = ("max_aggregate_risk_pct", "max_capital_exposure_pct",
            "max_single_position_capital_pct")
        if any(name not in portfolio for name in required_limits):
            raise ValueError("sidecar must explicitly configure aggregate-risk, capital, and single-position limits")
        for name in required_limits:
            try:
                value = Decimal(str(portfolio[name]))
            except (InvalidOperation, TypeError, ValueError) as exc:
                raise ValueError(f"portfolio policy {name} must be numeric") from exc
            if not value.is_finite() or not Decimal("0") < value <= Decimal("100"):
                raise ValueError(f"portfolio policy {name} must be finite and in (0, 100]")
        return source


def prepare_from_config(config_path: str | Path, *, output_dir: str | Path,
                        database_path: str | Path, refresh: bool = False,
                        include_current_asset_snapshot: bool = False,
                        feed: str | None = None) -> DatasetManifest:
    from dataclasses import replace
    config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    settings = get_settings()
    if feed is not None:
        settings = replace(settings, alpaca_data_feed=feed.lower())
    configuration = HistoricalDataConfiguration(feed=settings.alpaca_data_feed,
        availability_delay_seconds=settings.alpaca_sip_delay_minutes * 60
            if settings.alpaca_data_feed == "sip" else 0)
    database = SQLiteDatabase(f"sqlite:///{Path(database_path).resolve()}")
    candles = SQLiteHistoricalCandleRepository(database, configuration)
    fundamentals = SQLiteFundamentalRepository(database)
    preparer = HistoricalDatasetPreparer(candles, fundamentals, settings=settings,
        market_regime_configuration=config.get("market_regime_configuration", "exact_index"),
        reference_symbols=config.get("reference_symbols", ()))
    return preparer.prepare(symbols=config["symbols"], cik_by_symbol=config.get("cik_by_symbol", {}),
        start=date.fromisoformat(config["start"]), end=date.fromisoformat(config["end"]),
        output_dir=output_dir, research_inputs=config.get("research_inputs"), refresh=refresh,
        include_current_asset_snapshot=include_current_asset_snapshot)
