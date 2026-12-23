from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import logging
import re
from typing import Callable, Mapping, Protocol, Sequence
from zoneinfo import ZoneInfo

import exchange_calendars as xcals

from swing_trader.analysis.models import (
    AnalysisScanResult,
    CandidateAnalysis,
    CandidateStatus,
    CompanyIdentifier,
    CoverageProvenance,
    DataFreshness,
    ScanStatus,
)
from swing_trader.analysis.market_regime import MarketRegimeAssessment
from swing_trader.analysis.serialization import with_scan_id
from swing_trader.data.historical_bars import (
    DailyBar,
    HistoricalBarsResult,
    SymbolBarsResult,
    completed_trading_sessions,
)
from swing_trader.fundamentals.models import (
    CriterionStatus,
    FundamentalCriterionResult,
    FundamentalScreenResult,
)
from swing_trader.indicators import (
    IndicatorConfigurationError,
    TechnicalIndicatorEngine,
)
from swing_trader.indicators.technical import TechnicalIndicatorSnapshot
from swing_trader.screening.service import FundamentalScreeningService
from swing_trader.signals import (
    EntrySetupEvaluator,
    MarketConditionsEvaluator,
    RelativeStrengthEngine,
    TechnicalScoreCalculator,
    TrendTemplateEvaluator,
    VCPAnalyzer,
    VCPConfiguration,
)
from swing_trader.signals.models import MarketConditionsResult, TechnicalScore
from swing_trader.signals.models import VCPMeasurement, VCPStatus
from swing_trader.storage.repository import (
    AnalysisScanRepository,
    CoverageRecord,
    DatasetMetadata,
    HistoricalCandleRepository,
)
from swing_trader.universe.models import (
    AlpacaAssetRecord,
    SecurityClassification,
    UniverseAssetProvider,
    UniverseEligibility,
    UniverseRules,
)
from swing_trader.universe.service import UniverseEligibilityEvaluator


logger = logging.getLogger(__name__)
UTC = timezone.utc
NEW_YORK = ZoneInfo("America/New_York")
SYMBOL_PATTERN = re.compile(r"^[A-Z][A-Z0-9]*(?:[.-][A-Z0-9]+)*$")
BENCHMARK_SYMBOL = "SPY"
LOOKBACK_CALENDAR_DAYS = 400
MINIMUM_RS_PERCENTILE = Decimal("80")
HIGH_RS_PERCENTILE = Decimal("90")
MINIMUM_TECHNICAL_SCORE = Decimal("75")
FUNDAMENTAL_THRESHOLDS = {
    "quarterly_eps_growth_yoy": Decimal("25"),
    "quarterly_revenue_growth_yoy": Decimal("20"),
    "annual_eps_growth": Decimal("25"),
    "roe": Decimal("17"),
    "eps_growth_acceleration": Decimal("0"),
    "two_consecutive_quarters_growth": Decimal("0"),
    "earnings_surprises": Decimal("3"),
}
FUNDAMENTAL_METHODS = {
    "quarterly_eps_growth_yoy": "Direct quarterly diluted GAAP EPS year-over-year growth.",
    "quarterly_revenue_growth_yoy": "Standalone quarterly US-GAAP revenue year-over-year growth.",
    "annual_eps_growth": "Latest completed fiscal-year diluted GAAP EPS year-over-year growth.",
    "roe": "GAAP net income divided by average beginning and ending stockholders' equity.",
    "eps_growth_acceleration": "Latest EPS growth must exceed the preceding fiscal quarter.",
    "two_consecutive_quarters_growth": "Both latest consecutive quarters must have positive EPS and revenue growth.",
    "earnings_surprises": "At least three verified beats among the latest four reported quarters.",
}


def _now_utc() -> datetime:
    return datetime.now(UTC)


class AnalysisMarketDataClient(Protocol):
    def get_daily_bars(
        self,
        symbols: str | Sequence[str],
        start: date,
        end: date,
    ) -> HistoricalBarsResult: ...


@dataclass(frozen=True)
class AnalysisRules:
    lookback_calendar_days: int = LOOKBACK_CALENDAR_DAYS

    def __post_init__(self) -> None:
        if self.lookback_calendar_days < 300:
            raise ValueError("lookback_calendar_days must be at least 300")


class StockAnalysisPipeline:
    """Run a reproducible universe-to-ranked-candidate analysis scan."""

    def __init__(
        self,
        universe_provider: UniverseAssetProvider,
        candle_repository: HistoricalCandleRepository,
        scan_repository: AnalysisScanRepository,
        *,
        market_data_client: AnalysisMarketDataClient | None = None,
        fundamental_screening: FundamentalScreeningService | None = None,
        universe_rules: UniverseRules | None = None,
        analysis_rules: AnalysisRules | None = None,
        vcp_configuration: VCPConfiguration | None = None,
        now_provider: Callable[[], datetime] = _now_utc,
    ) -> None:
        self._universe_provider = universe_provider
        self._candles = candle_repository
        self._scan_repository = scan_repository
        self._market_data = market_data_client
        self._fundamentals = fundamental_screening
        self._universe_rules = universe_rules or UniverseRules()
        self._rules = analysis_rules or AnalysisRules()
        self._vcp = VCPAnalyzer(vcp_configuration)
        self._universe_evaluator = UniverseEligibilityEvaluator(self._universe_rules)
        self._trend = TrendTemplateEvaluator()
        self._relative_strength = RelativeStrengthEngine()
        self._entry = EntrySetupEvaluator()
        self._market_conditions = MarketConditionsEvaluator()
        self._score = TechnicalScoreCalculator()
        self._now_provider = now_provider

    def scan(
        self,
        *,
        as_of: datetime | None = None,
        observed_at: datetime | None = None,
        market_session_cutoff: date | None = None,
        watchlist: Sequence[str] | None = None,
        classifications: Mapping[str, SecurityClassification] | None = None,
        company_identifiers: Mapping[str, CompanyIdentifier] | None = None,
        market_regime_assessment: MarketRegimeAssessment | None = None,
        additional_data_symbols: Sequence[str] = (),
    ) -> AnalysisScanResult:
        scanned_at = observed_at or self._now_provider()
        if scanned_at.tzinfo is None or scanned_at.utcoffset() is None:
            raise ValueError("now_provider must return a timezone-aware datetime")
        scanned_at = scanned_at.astimezone(UTC)
        cutoff = (as_of or scanned_at)
        if cutoff.tzinfo is None or cutoff.utcoffset() is None:
            raise ValueError("as_of must be timezone-aware")
        cutoff = cutoff.astimezone(UTC)
        if cutoff > scanned_at:
            raise ValueError("as_of must not be later than the scan timestamp")
        if market_regime_assessment is not None and market_regime_assessment.as_of > cutoff:
            raise ValueError("market regime assessment must not be later than scan as_of")

        dataset = self._require_dataset_metadata()
        scan_issues: list[str] = []
        asset_by_symbol: dict[str, AlpacaAssetRecord | None] = {}
        universe_complete = True
        try:
            asset_batch = self._universe_provider.get_assets()
            universe_complete = asset_batch.complete
            scan_issues.extend(asset_batch.issues)
            if not asset_batch.complete and not asset_batch.issues:
                scan_issues.append(
                    "Alpaca asset-directory provider reported an incomplete retrieval."
                )
            if as_of is None and asset_batch.retrieved_at > scanned_at:
                scanned_at = asset_batch.retrieved_at.astimezone(UTC)
                cutoff = scanned_at
            asset_data_available = asset_batch.retrieved_at <= cutoff
            if not asset_data_available:
                universe_complete = False
                scan_issues.append(
                    "The Alpaca asset directory was retrieved after the requested "
                    "as-of time and cannot define that historical universe."
                )
            for asset in asset_batch.assets:
                symbol = asset.symbol.strip().upper()
                if not asset_data_available:
                    continue
                if asset.retrieved_at > cutoff:
                    universe_complete = False
                    scan_issues.append(
                        f"Asset listing for {symbol} was retrieved after the requested as-of time."
                    )
                    continue
                if not SYMBOL_PATTERN.fullmatch(symbol):
                    universe_complete = False
                    scan_issues.append(
                        f"Invalid symbol in Alpaca asset directory was skipped: {symbol!r}."
                    )
                    continue
                if symbol in asset_by_symbol:
                    asset_by_symbol[symbol] = None
                    scan_issues.append(
                        f"Duplicate Alpaca asset listing for {symbol}; listing eligibility is indeterminate."
                    )
                else:
                    asset_by_symbol[symbol] = asset
        except Exception as exc:
            universe_complete = False
            scan_issues.append(
                f"Alpaca asset-directory retrieval failed ({type(exc).__name__})."
            )
            logger.warning("Asset universe retrieval failed (%s)", type(exc).__name__)

        session_date, expected_sessions = _completed_sessions(
            cutoff,
            self._rules.lookback_calendar_days,
            session_cutoff=market_session_cutoff,
        )
        requested_start = session_date - timedelta(
            days=self._rules.lookback_calendar_days
        )
        if watchlist is None:
            requested_symbols = tuple(asset_by_symbol)
        else:
            requested_symbols = _normalize_watchlist(watchlist)
        if not requested_symbols:
            result = self._empty_scan(
                scanned_at,
                cutoff,
                session_date,
                requested_start,
                dataset,
                universe_complete,
                tuple(scan_issues or ("No securities were available to scan.",)),
            )
            self._scan_repository.persist_scan(result)
            return result

        classification_map = _normalize_classifications(classifications, scan_issues)
        identity_map = _normalize_company_identifiers(
            company_identifiers,
            cutoff,
            scan_issues,
        )
        extra_symbols = _normalize_watchlist(additional_data_symbols) if additional_data_symbols else ()
        symbols_for_data = tuple(dict.fromkeys((*requested_symbols, BENCHMARK_SYMBOL, *extra_symbols)))
        stored_candles = self._candles.get_candles(
            symbols_for_data,
            start=requested_start,
            end=session_date,
        )
        candles_by_symbol = _group_candles(stored_candles)
        refresh_symbols = tuple(
            symbol
            for symbol in symbols_for_data
            if not _has_current_candle(candles_by_symbol.get(symbol, ()), session_date)
        )
        retrieval_results: Mapping[str, SymbolBarsResult] = {}
        market_data_complete = True
        if refresh_symbols and self._market_data is None:
            market_data_complete = False
            scan_issues.append(
                "Existing candle history is stale or missing and no market-data client is configured."
            )
        elif refresh_symbols:
            try:
                history_result = self._market_data.get_daily_bars(
                    refresh_symbols,
                    requested_start,
                    session_date,
                )
            except Exception as exc:
                market_data_complete = False
                scan_issues.append(
                    f"Historical market-data retrieval failed ({type(exc).__name__})."
                )
                logger.warning(
                    "Historical market-data retrieval failed (%s)",
                    type(exc).__name__,
                )
            else:
                retrieval_results = history_result.symbols
                market_data_complete = history_result.status.value == "success"
                scan_issues.extend(history_result.issues)
                if not market_data_complete and not history_result.issues:
                    scan_issues.append(
                        "Historical market-data provider reported an incomplete retrieval."
                    )
                self._candles.persist_historical_result(
                    history_result,
                    requested_start,
                    session_date,
                    source="stock_analysis_pipeline",
                )
                # Prospective scans may consume a just-completed provider response
                # only from its actual retrieval time. Explicit as_of scans are
                # historical and must never advance to a later observation.
                retrieved_at = history_result.retrieved_at
                if as_of is None and retrieved_at is not None:
                    if retrieved_at.tzinfo is None or retrieved_at.utcoffset() is None:
                        raise ValueError("historical provider retrieved_at must be timezone-aware")
                    retrieved_at = retrieved_at.astimezone(UTC)
                    retrieved_session, _ = _completed_sessions(
                        retrieved_at, self._rules.lookback_calendar_days)
                    if retrieved_session != session_date:
                        raise ValueError(
                            "market-data retrieval crossed into another XNYS session; "
                            "retry the prospective scan for the new session"
                        )
                    if retrieved_at > cutoff:
                        cutoff = retrieved_at
                        scanned_at = max(scanned_at, retrieved_at)

        all_candles = self._candles.get_candles(
            symbols_for_data,
            start=requested_start,
            end=session_date,
        )
        candles_by_symbol = _group_candles(all_candles)
        try:
            indicator_batch = TechnicalIndicatorEngine(
                self._candles,
                benchmark_symbol=BENCHMARK_SYMBOL,
                now_provider=lambda: cutoff,
            ).calculate(
                symbols_for_data,
                as_of=session_date,
                availability_as_of=cutoff,
            )
        except IndicatorConfigurationError:
            raise

        snapshots = indicator_batch.results
        stock_snapshots = {
            symbol: snapshots[symbol] for symbol in requested_symbols
        }
        benchmark_snapshot = snapshots.get(BENCHMARK_SYMBOL)
        benchmark_candles = candles_by_symbol.get(
            BENCHMARK_SYMBOL, ()
        )
        benchmark_price = _current_close(
            benchmark_candles,
            benchmark_snapshot.as_of if benchmark_snapshot else None,
            session_date,
        )
        market_conditions = (
            self._market_conditions.evaluate(benchmark_snapshot, benchmark_price)
            if benchmark_snapshot is not None
            else None
        )

        prices: dict[str, Decimal | None] = {}
        fresh: dict[str, bool] = {}
        for symbol in requested_symbols:
            snapshot = snapshots[symbol]
            close = _current_close(
                candles_by_symbol.get(symbol, ()),
                snapshot.as_of,
                session_date,
            )
            prices[symbol] = close
            fresh[symbol] = close is not None and snapshot.as_of == session_date
        eligibility: dict[str, UniverseEligibility] = {}
        for symbol in requested_symbols:
            snapshot = snapshots[symbol]
            classification = classification_map.get(symbol)
            if classification is not None and classification.symbol.upper() != symbol:
                scan_issues.append(
                    f"Classification symbol mismatch for {symbol}; classification discarded."
                )
                classification = None
            dollar_volume = (
                _decimal(snapshot.average_daily_dollar_volume_50.value)
                if fresh[symbol]
                else None
            )
            eligibility[symbol] = self._universe_evaluator.evaluate(
                asset_by_symbol.get(symbol),
                classification,
                price=prices[symbol] if fresh[symbol] else None,
                average_daily_dollar_volume=dollar_volume,
                as_of=cutoff,
                symbol=symbol,
            )

        rank_eligibility = {
            symbol: eligibility[symbol].status for symbol in requested_symbols
        }
        if watchlist is None and not universe_complete:
            rank_eligibility = {
                symbol: (
                    CriterionStatus.FAIL
                    if status is CriterionStatus.FAIL
                    else CriterionStatus.INDETERMINATE
                )
                for symbol, status in rank_eligibility.items()
            }
        relative_results = self._relative_strength.rank(
            stock_snapshots,
            rank_eligibility,
            {symbol: eligibility[symbol].industry for symbol in requested_symbols},
        )
        candidates: list[CandidateAnalysis] = []
        for symbol in requested_symbols:
            snapshot = snapshots[symbol]
            asset = asset_by_symbol.get(symbol)
            classification = classification_map.get(symbol)
            if classification is not None and classification.symbol.upper() != symbol:
                classification = None
            if (
                classification is not None
                and classification.available_at is not None
                and classification.available_at > cutoff
            ):
                classification = None
            current_price = prices[symbol] if fresh[symbol] else None
            trend = self._trend.evaluate(snapshot, current_price)
            vcp = self._vcp.analyze(
                symbol,
                candles_by_symbol.get(symbol, ()),
                expected_sessions,
            )
            if dataset.feed.lower() == "iex":
                # IEX is one venue. Its reported volume cannot establish the
                # market-wide contraction/confirmation required by VCP scoring.
                measurements = tuple(
                    replace(item, value=None, points=None,
                        explanation="Indeterminate: IEX volume is exchange-specific and does not cover consolidated market volume.")
                    if item.name == "volume_contraction" else item
                    for item in vcp.measurements
                )
                vcp = replace(vcp, status=VCPStatus.INDETERMINATE, confidence=None,
                    measurements=measurements,
                    explanation=(vcp.explanation + " Volume-dependent VCP scoring is indeterminate because the configured IEX feed is not consolidated.").strip())
            market = market_conditions or _indeterminate_market_result()
            entry_setup = self._entry.evaluate(vcp, current_price)
            technical_score = self._score.calculate(
                trend,
                relative_results[symbol],
                vcp,
                entry_setup,
                market,
            )
            company_identifier = identity_map.get(symbol)
            cik = company_identifier.cik if company_identifier else None
            fundamental_result, fundamental_criteria = self._screen_fundamentals(
                symbol,
                cik,
                cutoff,
                scanned_at,
            )
            freshness = _freshness(
                snapshot,
                session_date,
                retrieval_results.get(symbol),
                candles_by_symbol.get(symbol, ()),
                self._candles.get_coverage_records(symbol),
            )
            candidate = _build_candidate(
                symbol=symbol,
                scanned_at=scanned_at,
                cik=cik,
                company_identifier=company_identifier,
                asset=asset,
                classification=classification,
                universe=eligibility[symbol],
                fundamental_result=fundamental_result,
                fundamental_criteria=fundamental_criteria,
                trend=trend,
                relative_strength=relative_results[symbol],
                vcp=vcp,
                technical_score=technical_score,
                freshness=freshness,
                minimum_rs=MINIMUM_RS_PERCENTILE,
                minimum_score=MINIMUM_TECHNICAL_SCORE,
            )
            candidates.append(candidate)

        qualified = sorted(
            (item for item in candidates if item.status is CandidateStatus.QUALIFIED),
            key=lambda item: (
                -(item.technical_score.score or Decimal("0")),
                -(item.relative_strength.percentile or Decimal("0")),
                item.symbol,
            ),
        )
        ranks = {item.symbol: rank for rank, item in enumerate(qualified, start=1)}
        ordered_candidates = tuple(
            replace(item, rank=ranks.get(item.symbol))
            for item in sorted(
                candidates,
                key=lambda item: (
                    0 if item.symbol in ranks else 1,
                    ranks.get(item.symbol, 0)
                    if item.symbol in ranks
                    else -(item.technical_score.partial_points),
                    item.symbol,
                ),
            )
        )
        has_indeterminate = any(
            candidate.indeterminate_requirements for candidate in candidates
        )
        scan_status = (
            ScanStatus.PARTIAL
            if scan_issues or not universe_complete or not market_data_complete or has_indeterminate
            else ScanStatus.COMPLETE
        )
        result = AnalysisScanResult(
            scan_id="pending",
            scanned_at=scanned_at,
            as_of=cutoff,
            session_date=session_date,
            requested_start=requested_start,
            requested_end=session_date,
            benchmark_symbol=BENCHMARK_SYMBOL,
            status=scan_status,
            candidates=ordered_candidates,
            issues=tuple(dict.fromkeys(scan_issues)),
            dataset_provider=dataset.provider,
            dataset_feed=dataset.feed,
            price_adjustment=dataset.adjustment,
            timeframe=dataset.timeframe,
            dataset_initialized_at=dataset.initialized_at,
            rules=self._rule_snapshot(),
            input_bars=tuple(
                sorted(
                    all_candles,
                    key=lambda item: (item.symbol, item.timestamp),
                )
            ),
            market_regime_assessment=market_regime_assessment,
        )
        result = with_scan_id(result)
        self._scan_repository.persist_scan(result)
        return result

    @property
    def candle_repository(self) -> HistoricalCandleRepository:
        """Repository used for this scan, exposed for deterministic replay setup."""
        return self._candles

    @property
    def scan_repository(self) -> AnalysisScanRepository:
        return self._scan_repository

    def _screen_fundamentals(
        self,
        symbol: str,
        cik: str | None,
        as_of: datetime,
        evaluated_at: datetime,
    ) -> tuple[FundamentalScreenResult | None, tuple[FundamentalCriterionResult, ...]]:
        reason = (
            "No point-in-time company identifier is available."
            if cik is None
            else "Fundamental screening service is not configured."
            if self._fundamentals is None
            else None
        )
        if reason is None:
            try:
                result = self._fundamentals.screen_company(
                    cik,
                    symbol,
                    as_of,
                    evaluated_at=evaluated_at,
                )
                if (
                    result.cik != cik
                    or result.symbol.upper() != symbol
                    or result.as_of != as_of
                ):
                    raise ValueError(
                        "Fundamental screen response does not match the requested "
                        "company and as-of timestamp."
                    )
                return result, result.criteria
            except Exception as exc:
                reason = f"Fundamental screening failed ({type(exc).__name__})."
                logger.warning(
                    "Fundamental screening failed for %s (%s)",
                    symbol,
                    type(exc).__name__,
                )
        return None, _indeterminate_fundamental_criteria(reason)

    def _require_dataset_metadata(self) -> DatasetMetadata:
        metadata = self._candles.get_dataset_metadata()
        if metadata is None or metadata.adjustment != "split":
            raise IndicatorConfigurationError(
                "Analysis requires persisted split-adjusted candle metadata."
            )
        return metadata

    def _rule_snapshot(self) -> dict[str, str | Decimal | int]:
        rules: dict[str, str | Decimal | int] = {
            "min_share_price": self._universe_rules.min_share_price,
            "min_average_daily_dollar_volume": self._universe_rules.min_average_daily_dollar_volume,
            "dollar_volume_window": self._universe_rules.dollar_volume_window,
            "allowed_exchanges": ",".join(sorted(self._universe_rules.allowed_exchanges)),
            "lookback_calendar_days": self._rules.lookback_calendar_days,
            "benchmark_symbol": BENCHMARK_SYMBOL,
            "relative_return_3m_weight": Decimal("0.50"),
            "relative_return_6m_weight": Decimal("0.30"),
            "relative_return_12m_weight": Decimal("0.20"),
            "minimum_rs_percentile": MINIMUM_RS_PERCENTILE,
            "high_rs_percentile": HIGH_RS_PERCENTILE,
            "trend_points_per_condition": Decimal("2.5"),
            "relative_strength_universe_points": Decimal("16"),
            "relative_strength_industry_points": Decimal("4"),
            "minimum_technical_score": MINIMUM_TECHNICAL_SCORE,
            "trend_200_slope_lookback": 20,
            "vcp_prior_advance_sessions": self._vcp.configuration.prior_advance_sessions,
            "vcp_consolidation_sessions": self._vcp.configuration.consolidation_sessions,
            "vcp_minimum_prior_advance_pct": Decimal("30"),
            "vcp_minimum_contraction_pct": self._vcp.configuration.minimum_contraction_pct,
            "vcp_maximum_contraction_pct": self._vcp.configuration.maximum_contraction_pct,
            "vcp_pivot_radius": self._vcp.configuration.pivot_radius,
            "vcp_maximum_pivot_distance_pct": self._vcp.configuration.maximum_pivot_distance_pct,
            "vcp_maximum_tight_range_pct": self._vcp.configuration.maximum_tight_range_pct,
            "vcp_progressive_weight": Decimal("30"),
            "vcp_volume_weight": Decimal("25"),
            "vcp_tightness_weight": Decimal("20"),
            "vcp_prior_trend_weight": Decimal("15"),
            "vcp_structure_weight": Decimal("10"),
            "high_rs_bonus_points": self._score.HIGH_RS_BONUS,
            "market_points_per_condition": Decimal("5"),
        }
        rules.update(
            {
                f"fundamental_threshold_{name}": threshold
                for name, threshold in FUNDAMENTAL_THRESHOLDS.items()
            }
        )
        return rules

    def _empty_scan(
        self,
        scanned_at: datetime,
        as_of: datetime,
        session_date: date,
        requested_start: date,
        dataset: DatasetMetadata,
        universe_complete: bool,
        issues: tuple[str, ...],
    ) -> AnalysisScanResult:
        result = AnalysisScanResult(
            scan_id="pending",
            scanned_at=scanned_at,
            as_of=as_of,
            session_date=session_date,
            requested_start=requested_start,
            requested_end=session_date,
            benchmark_symbol=BENCHMARK_SYMBOL,
            status=ScanStatus.FAILURE if not universe_complete else ScanStatus.PARTIAL,
            candidates=(),
            issues=issues,
            dataset_provider=dataset.provider,
            dataset_feed=dataset.feed,
            price_adjustment=dataset.adjustment,
            timeframe=dataset.timeframe,
            dataset_initialized_at=dataset.initialized_at,
            rules=self._rule_snapshot(),
            input_bars=(),
        )
        return with_scan_id(result)


def _build_candidate(
    *,
    symbol: str,
    scanned_at: datetime,
    cik: str | None,
    company_identifier: CompanyIdentifier | None,
    asset: AlpacaAssetRecord | None,
    classification: SecurityClassification | None,
    universe: UniverseEligibility,
    fundamental_result: FundamentalScreenResult | None,
    fundamental_criteria: tuple[FundamentalCriterionResult, ...],
    trend: TrendTemplateResult,
    relative_strength: RelativeStrengthResult,
    vcp: VCPResult,
    technical_score: TechnicalScore,
    freshness: DataFreshness,
    minimum_rs: Decimal,
    minimum_score: Decimal,
) -> CandidateAnalysis:
    failed: list[str] = []
    indeterminate: list[str] = []
    failed.extend(
        f"universe.{check.name}"
        for check in universe.checks
        if check.status is CriterionStatus.FAIL
    )
    indeterminate.extend(
        f"universe.{check.name}"
        for check in universe.checks
        if check.status is CriterionStatus.INDETERMINATE
    )
    if universe.status is CriterionStatus.FAIL and not any(
        check.status is CriterionStatus.FAIL for check in universe.checks
    ):
        failed.append("universe.eligibility")
    elif universe.status is CriterionStatus.INDETERMINATE and not any(
        check.status is CriterionStatus.INDETERMINATE for check in universe.checks
    ):
        indeterminate.append("universe.eligibility")
    failed.extend(
        f"fundamental.{criterion.name}"
        for criterion in fundamental_criteria
        if criterion.status is CriterionStatus.FAIL
    )
    indeterminate.extend(
        f"fundamental.{criterion.name}"
        for criterion in fundamental_criteria
        if criterion.status is CriterionStatus.INDETERMINATE
    )
    if (
        len(fundamental_criteria) != len(FUNDAMENTAL_THRESHOLDS)
        or {criterion.name for criterion in fundamental_criteria}
        != set(FUNDAMENTAL_THRESHOLDS)
    ):
        indeterminate.append("fundamental.required_criteria_coverage")
    failed.extend(
        f"trend.{condition.name}"
        for condition in trend.conditions
        if condition.status is CriterionStatus.FAIL
    )
    indeterminate.extend(
        f"trend.{condition.name}"
        for condition in trend.conditions
        if condition.status is CriterionStatus.INDETERMINATE
    )
    if len(trend.conditions) != 8:
        indeterminate.append("trend.required_condition_coverage")
    if trend.status is CriterionStatus.FAIL and not any(
        condition.status is CriterionStatus.FAIL for condition in trend.conditions
    ):
        failed.append("trend.template")
    elif trend.status is CriterionStatus.INDETERMINATE and not any(
        condition.status is CriterionStatus.INDETERMINATE
        for condition in trend.conditions
    ):
        indeterminate.append("trend.template")
    if relative_strength.status is CriterionStatus.INDETERMINATE:
        indeterminate.append("relative_strength")
    elif relative_strength.status is CriterionStatus.FAIL:
        failed.append("relative_strength.minimum_percentile")
    elif relative_strength.percentile is None:
        indeterminate.append("relative_strength.percentile")
    elif relative_strength.percentile < minimum_rs:
        failed.append("relative_strength.minimum_percentile")
    if freshness.status is CriterionStatus.INDETERMINATE:
        indeterminate.append("data_freshness")
    elif freshness.status is CriterionStatus.FAIL:
        failed.append("data_freshness")
    if technical_score.score is None or not technical_score.complete:
        incomplete_components = tuple(
            component
            for component in technical_score.components
            if not component.complete or component.points is None
        )
        indeterminate.extend(
            f"technical_score.{component.name}"
            for component in incomplete_components
        )
        if not incomplete_components:
            indeterminate.append(
                "technical_score.value"
                if technical_score.score is None
                else "technical_score.completeness"
            )
    elif technical_score.score < minimum_score:
        failed.append("technical_score.minimum_score")

    if failed:
        status = CandidateStatus.REJECTED
        explanation = "Failed hard requirements: " + ", ".join(dict.fromkeys(failed))
    elif indeterminate:
        status = CandidateStatus.INDETERMINATE
        explanation = "Required inputs remain indeterminate: " + ", ".join(
            dict.fromkeys(indeterminate)
        )
    else:
        status = CandidateStatus.QUALIFIED
        explanation = "All hard gates passed and the complete technical score met its minimum."
    return CandidateAnalysis(
        symbol=symbol,
        name=asset.name if asset else symbol,
        scanned_at=scanned_at,
        cik=cik,
        company_identifier=company_identifier,
        asset=asset,
        classification=classification,
        universe=universe,
        fundamental_result=fundamental_result,
        fundamental_criteria=fundamental_criteria,
        trend_template=trend,
        relative_strength=relative_strength,
        vcp=vcp,
        technical_score=technical_score,
        freshness=freshness,
        status=status,
        rank=None,
        failed_requirements=tuple(dict.fromkeys(failed)),
        indeterminate_requirements=tuple(dict.fromkeys(indeterminate)),
        explanation=explanation,
    )


def _indeterminate_fundamental_criteria(
    reason: str,
) -> tuple[FundamentalCriterionResult, ...]:
    return tuple(
        FundamentalCriterionResult(
            name=name,
            status=CriterionStatus.INDETERMINATE,
            value=None,
            threshold=threshold,
            source_references=(),
            calculation_method=FUNDAMENTAL_METHODS[name],
            explanation=reason,
        )
        for name, threshold in FUNDAMENTAL_THRESHOLDS.items()
    )


def _freshness(
    snapshot: TechnicalIndicatorSnapshot,
    requested_session: date,
    provider_result: SymbolBarsResult | None,
    candles: Sequence[DailyBar],
    coverage_records: Sequence[CoverageRecord],
) -> DataFreshness:
    latest = max((item.timestamp.date() for item in candles), default=None)
    issues: list[str] = []
    if latest != requested_session or snapshot.as_of != requested_session:
        issues.append(
            "Latest stored candle is not the latest completed XNYS session for the scan."
        )
        status = CriterionStatus.INDETERMINATE
    else:
        status = CriterionStatus.PASS
    provider_status = getattr(provider_result, "status", None)
    if provider_status is not None:
        provider_status = getattr(provider_status, "value", provider_status)
        provider_status = str(provider_status)
        if provider_status in {"failure", "partial"}:
            issues.extend(getattr(provider_result, "issues", ()))
            status = CriterionStatus.INDETERMINATE
            if not getattr(provider_result, "issues", ()):
                issues.append(
                    f"Per-symbol market-data retrieval was {provider_status}."
                )
    if snapshot.data_quality.validation_issues:
        issues.extend(snapshot.data_quality.validation_issues)
        status = CriterionStatus.INDETERMINATE
    if snapshot.data_quality.missing_sessions:
        issues.append(
            "One or more internal XNYS sessions are missing from the stored history."
        )
        status = CriterionStatus.INDETERMINATE
    return DataFreshness(
        status=status,
        requested_session=requested_session,
        latest_candle_session=latest,
        provider_status=provider_status,
        issues=tuple(dict.fromkeys(issues)),
        missing_sessions=snapshot.data_quality.missing_sessions,
        unverified_leading_sessions=snapshot.data_quality.unverified_leading_sessions,
        unverified_trailing_sessions=snapshot.data_quality.unverified_trailing_sessions,
        snapshot_quality=snapshot.data_quality,
        coverage_provenance=tuple(
            CoverageProvenance(
                requested_start=record.requested_start,
                requested_end=record.requested_end,
                status=record.status.value,
                completeness_established=record.completeness_established,
                recorded_at=record.recorded_at,
                provider=record.provider,
                issues=record.issues,
                coverage_notes=record.coverage_notes,
            )
            for record in coverage_records
        ),
    )


def _completed_sessions(as_of: datetime, lookback_days: int, *,
                        session_cutoff: date | None = None) -> tuple[date, tuple[date, ...]]:
    session_today = as_of.astimezone(NEW_YORK).date()
    end = session_cutoff or session_today
    if session_cutoff is not None:
        if not isinstance(session_cutoff, date) or isinstance(session_cutoff, datetime):
            raise ValueError("market_session_cutoff must be an XNYS session date")
        calendar = xcals.get_calendar("XNYS")
        if not calendar.is_session(session_cutoff.isoformat()):
            raise ValueError("market_session_cutoff must be an XNYS session date")
    start = end - timedelta(days=lookback_days)
    sessions = tuple(
        sorted(
            completed_trading_sessions(
                start,
                end,
                now=as_of,
            )
        )
    )
    if not sessions:
        raise ValueError("No completed XNYS sessions exist in the requested date range.")
    if session_cutoff is not None and sessions[-1] != session_cutoff:
        raise ValueError("market_session_cutoff is not completed as of the supplied availability timestamp")
    return sessions[-1], sessions


def _normalize_watchlist(symbols: Sequence[str]) -> tuple[str, ...]:
    normalized: list[str] = []
    for symbol in symbols:
        if not isinstance(symbol, str):
            raise TypeError("Every watchlist symbol must be a string")
        value = symbol.strip().upper()
        if not SYMBOL_PATTERN.fullmatch(value):
            raise ValueError(f"Invalid watchlist symbol format: {value!r}")
        if value not in normalized:
            normalized.append(value)
    return tuple(normalized)


def _normalize_classifications(
    classifications: Mapping[str, SecurityClassification] | None,
    issues: list[str],
) -> dict[str, SecurityClassification]:
    normalized: dict[str, SecurityClassification] = {}
    for key, value in (classifications or {}).items():
        if not isinstance(key, str):
            issues.append("A security classification has a non-string mapping key; ignored.")
            continue
        symbol = key.strip().upper()
        if not isinstance(value, SecurityClassification):
            issues.append(
                f"Invalid security classification for {symbol}; classification ignored."
            )
            continue
        if symbol != value.symbol.strip().upper():
            issues.append(
                f"Classification key does not match its symbol for {symbol}; record ignored."
            )
            continue
        normalized[symbol] = value
    return normalized


def _normalize_company_identifiers(
    company_identifiers: Mapping[str, CompanyIdentifier] | None,
    as_of: datetime,
    issues: list[str],
) -> dict[str, CompanyIdentifier]:
    normalized: dict[str, CompanyIdentifier] = {}
    for key, value in (company_identifiers or {}).items():
        if not isinstance(key, str):
            issues.append("A company identifier has a non-string mapping key; ignored.")
            continue
        if not isinstance(value, CompanyIdentifier):
            issues.append(
                f"Company identifier for {key} lacks point-in-time provenance; "
                "fundamental result is indeterminate."
            )
            continue
        symbol = key.strip().upper()
        if symbol != value.symbol.strip().upper():
            issues.append(
                f"Company identifier key does not match its symbol for {symbol}; "
                "record ignored."
            )
            continue
        if value.available_at > as_of:
            issues.append(
                f"Company identifier for {symbol} was not available by the scan's as-of time."
            )
            continue
        normalized[symbol] = value
    return normalized


def _group_candles(candles: Sequence[DailyBar]) -> dict[str, tuple[DailyBar, ...]]:
    grouped: dict[str, list[DailyBar]] = {}
    for candle in candles:
        grouped.setdefault(candle.symbol.strip().upper(), []).append(candle)
    return {
        symbol: tuple(sorted(items, key=lambda item: item.timestamp))
        for symbol, items in grouped.items()
    }


def _has_current_candle(candles: Sequence[DailyBar], session: date) -> bool:
    return any(item.timestamp.date() == session for item in candles)


def _current_close(
    candles: Sequence[DailyBar],
    snapshot_date: date | None,
    requested_session: date,
) -> Decimal | None:
    if snapshot_date != requested_session:
        return None
    closes = [
        item.close
        for item in candles
        if item.timestamp.date() == requested_session
    ]
    return Decimal(str(closes[0])) if len(closes) == 1 else None


def _decimal(value: float | None) -> Decimal | None:
    return Decimal(str(value)) if value is not None else None


def _indeterminate_market_result() -> MarketConditionsResult:
    from swing_trader.signals.models import MarketConditionsResult, TrendCondition

    conditions = tuple(
        TrendCondition(
            name,
            CriterionStatus.INDETERMINATE,
            None,
            None,
            "Benchmark history is unavailable.",
        )
        for name in (
            "benchmark_above_sma_50",
            "benchmark_above_sma_200",
            "benchmark_sma_50_above_sma_200",
        )
    )
    return MarketConditionsResult(
        CriterionStatus.INDETERMINATE,
        conditions,
        "Benchmark history is unavailable.",
    )


