from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from swing_trader.analysis import CompanyIdentifier, StockAnalysisPipeline
from swing_trader.analysis.models import CandidateStatus, DataFreshness
from swing_trader.analysis.pipeline import _build_candidate
from swing_trader.data.historical_bars import (
    DailyBar,
    HistoricalDataConfiguration,
    completed_trading_sessions,
)
from swing_trader.fundamentals.models import (
    CriterionStatus,
    FundamentalCriterionResult,
)
from swing_trader.indicators.technical import (
    IndicatorDataQuality,
    IndicatorValue,
    RelativePeriodPerformance,
    RelativePerformance,
    TechnicalIndicatorSnapshot,
)
from swing_trader.signals import (
    TechnicalScoreCalculator,
    TrendTemplateEvaluator,
    VCPAnalyzer,
    VCPConfiguration,
    VCPStatus,
)
from swing_trader.signals.models import (
    MarketConditionsResult,
    RelativeStrengthResult,
    ScoreComponent,
    TrendCondition,
    TrendTemplateResult,
)
from swing_trader.signals.relative_strength import RelativeStrengthEngine
from swing_trader.storage import (
    SQLiteAnalysisScanRepository,
    SQLiteDatabase,
    SQLiteHistoricalCandleRepository,
)
from swing_trader.config import Settings
from swing_trader.universe import (
    AlpacaAssetRecord,
    AlpacaAssetUniverseProvider,
    MarketCapCategory,
    SecurityClassification,
    UniverseAssetBatch,
    UniverseEligibility,
    UniverseEligibilityEvaluator,
    UniverseRules,
)
from swing_trader.universe.alpaca import UniverseProviderError


UTC = timezone.utc
NOW = datetime(2025, 1, 6, 22, tzinfo=UTC)
DATA_CONFIGURATION = HistoricalDataConfiguration(
    provider="alpaca",
    feed="iex",
    adjustment="split",
)


def _snapshot(
    symbol: str = "AAA",
    *,
    weighted_return: float | None = 10.0,
    stock_returns: tuple[float | None, float | None, float | None] = (10, 20, 30),
    benchmark_returns: tuple[float | None, float | None, float | None] = (5, 10, 15),
    excess_returns: tuple[float | None, float | None, float | None] = (5, 10, 15),
    sma_values: dict[int, float | None] | None = None,
    sma_200_prior: float | None = 80,
    high_52: float | None = 120,
    low_52: float | None = 70,
) -> TechnicalIndicatorSnapshot:
    sma_values = sma_values or {10: 98, 20: 97, 50: 95, 150: 90, 200: 85}
    periods = ("3m", "6m", "12m")
    relative_periods = {
        period: RelativePeriodPerformance(
            IndicatorValue(stock_returns[index]),
            IndicatorValue(benchmark_returns[index]),
            IndicatorValue(excess_returns[index]),
        )
        for index, period in enumerate(periods)
    }
    return TechnicalIndicatorSnapshot(
        symbol=symbol,
        as_of=date(2025, 1, 6),
        sma={period: IndicatorValue(value) for period, value in sma_values.items()},
        sma_200_20_sessions_ago=IndicatorValue(sma_200_prior),
        high_52_week=IndicatorValue(high_52),
        low_52_week=IndicatorValue(low_52),
        distance_from_52_week_high_pct=IndicatorValue(0),
        distance_from_52_week_low_pct=IndicatorValue(0),
        daily_return_pct=IndicatorValue(0),
        return_3m_pct=IndicatorValue(10),
        return_6m_pct=IndicatorValue(20),
        return_12m_pct=IndicatorValue(30),
        atr_14=IndicatorValue(1),
        average_daily_volume_50=IndicatorValue(500_000),
        average_daily_dollar_volume_50=IndicatorValue(50_000_000),
        relative_performance=RelativePerformance(
            relative_periods,
            IndicatorValue(weighted_return),
        ),
        data_quality=IndicatorDataQuality((), (), (), (), (), (), True),
    )


def _asset(symbol: str, *, retrieved_at: datetime = NOW, exchange: str = "NASDAQ"):
    return AlpacaAssetRecord(
        symbol=symbol,
        name=f"{symbol} Corporation",
        exchange=exchange,
        asset_class="us_equity",
        status="active",
        tradable=True,
        retrieved_at=retrieved_at,
    )


def _classification(
    symbol: str,
    *,
    industry: str = "Technology",
    available_at: datetime = NOW,
    is_etf: bool | None = False,
) -> SecurityClassification:
    return SecurityClassification(
        symbol=symbol,
        individual_stock=True,
        is_etf=is_etf,
        is_otc=False,
        is_leveraged=False,
        industry=industry,
        market_cap_category=MarketCapCategory.UNKNOWN,
        provider="test-classifier",
        source_id=f"classification:{symbol}",
        available_at=available_at,
    )


def test_universe_threshold_boundaries_and_unknown_classification_fail_closed():
    evaluator = UniverseEligibilityEvaluator(
        UniverseRules(
            min_share_price=Decimal("5"),
            min_average_daily_dollar_volume=Decimal("10000000"),
        )
    )
    result = evaluator.evaluate(
        _asset("AAA"),
        _classification("AAA"),
        price=Decimal("5"),
        average_daily_dollar_volume=Decimal("10000000"),
        as_of=NOW,
    )
    assert result.status is CriterionStatus.PASS

    missing = evaluator.evaluate(
        _asset("AAA"),
        None,
        price=Decimal("5"),
        average_daily_dollar_volume=Decimal("10000000"),
        as_of=NOW,
    )
    assert missing.status is CriterionStatus.INDETERMINATE
    assert any(check.name == "security_classification" for check in missing.checks)


def test_universe_rejects_etfs_and_future_listing_data():
    evaluator = UniverseEligibilityEvaluator()
    etf = evaluator.evaluate(
        _asset("AAA"),
        _classification("AAA", is_etf=True),
        price=Decimal("20"),
        average_daily_dollar_volume=Decimal("20000000"),
        as_of=NOW,
    )
    assert etf.status is CriterionStatus.FAIL
    assert any(
        check.name == "exclude_etf" and check.status is CriterionStatus.FAIL
        for check in etf.checks
    )

    historical = evaluator.evaluate(
        _asset("AAA", retrieved_at=NOW),
        _classification("AAA", available_at=NOW - timedelta(days=2)),
        price=Decimal("20"),
        average_daily_dollar_volume=Decimal("20000000"),
        as_of=NOW - timedelta(days=1),
    )
    assert historical.status is CriterionStatus.INDETERMINATE
    assert any(check.name == "asset_listing" for check in historical.checks)


def test_alpaca_universe_adapter_is_read_only_and_marks_only_available_fields():
    class Client:
        def __init__(self):
            self.request = None

        def get_all_assets(self, filter=None):
            self.request = filter
            return [
                SimpleNamespace(
                    symbol="AAA",
                    name="AAA Corporation",
                    exchange="NASDAQ",
                    asset_class="us_equity",
                    status="active",
                    tradable=True,
                )
            ]

    client = Client()
    provider = AlpacaAssetUniverseProvider(
        Settings(alpaca_api_key="test-key", alpaca_api_secret="test-secret"),
        client=client,
    )
    batch = provider.get_assets()
    assert batch.complete
    assert batch.assets[0].symbol == "AAA"
    assert batch.assets[0].retrieved_at.tzinfo is not None
    assert client.request.asset_class.value == "us_equity"
    assert client.request.status.value == "active"


def test_alpaca_universe_adapter_requires_credentials_without_client():
    with pytest.raises(UniverseProviderError, match="ALPACA_API_KEY"):
        AlpacaAssetUniverseProvider(
            Settings(alpaca_api_key="", alpaca_api_secret="")
        )


@pytest.mark.parametrize(
    ("changes", "condition_index"),
    [
        ({"price": 90}, 0),
        ({"price": 85}, 1),
        ({"sma_values": {10: 98, 20: 97, 50: 95, 150: 85, 200: 85}}, 2),
        ({"sma_200_prior": 85}, 3),
        ({"sma_values": {10: 98, 20: 97, 50: 90, 150: 90, 200: 85}}, 4),
        ({"price": 95}, 5),
        ({"price": 90}, 6),
        ({"price": 89}, 7),
    ],
)
def test_trend_template_conditions_are_independent(changes, condition_index):
    kwargs = {}
    price = changes.get("price", 100)
    for key in ("sma_values", "sma_200_prior"):
        if key in changes:
            kwargs[key] = changes[key]
    snapshot = _snapshot(**kwargs)
    if condition_index == 6:
        snapshot = replace(snapshot, low_52_week=IndicatorValue(70))
        price = 90
    if condition_index == 7:
        snapshot = replace(snapshot, high_52_week=IndicatorValue(120))
        price = 89
    result = TrendTemplateEvaluator().evaluate(snapshot, Decimal(str(price)))
    assert len(result.conditions) == 8
    assert result.conditions[condition_index].status is CriterionStatus.FAIL


def test_trend_template_ratio_boundaries_are_inclusive():
    evaluator = TrendTemplateEvaluator()
    snapshot = _snapshot(low_52=100, high_52=130)
    result = evaluator.evaluate(snapshot, Decimal("130"))
    assert result.conditions[6].status is CriterionStatus.PASS
    assert result.conditions[7].status is CriterionStatus.PASS


def test_relative_strength_percentiles_and_missing_history():
    results = RelativeStrengthEngine().rank(
        {
            "LOW": _snapshot("LOW", weighted_return=0),
            "MID": _snapshot("MID", weighted_return=10),
            "HIGH": _snapshot("HIGH", weighted_return=20),
            "MISSING": _snapshot(
                "MISSING",
                weighted_return=None,
                benchmark_returns=(None, None, None),
                excess_returns=(None, None, None),
            ),
        },
        {symbol: CriterionStatus.PASS for symbol in ("LOW", "MID", "HIGH", "MISSING")},
        {
            "LOW": "Industrials",
            "MID": "Healthcare",
            "HIGH": "Technology",
            "MISSING": "Energy",
        },
    )
    assert results["LOW"].percentile == Decimal("1")
    assert results["MID"].percentile == Decimal("50")
    assert results["HIGH"].percentile == Decimal("99")
    assert results["HIGH"].status is CriterionStatus.PASS
    assert results["MISSING"].status is CriterionStatus.INDETERMINATE
    assert results["MISSING"].percentile is None


def _vcp_fixture():
    sessions = sorted(
        completed_trading_sessions(
            date(2023, 12, 1),
            date(2025, 1, 6),
            now=NOW,
        )
    )[-186:]
    bars: list[DailyBar] = []
    for index, session in enumerate(sessions[:126]):
        close = 50 + index * 0.4
        bars.append(
            DailyBar(
                "AAA",
                datetime.combine(session, datetime.min.time(), tzinfo=UTC),
                close,
                close + 1,
                close - 1,
                close,
                1000,
            )
        )
    base = []
    for index, session in enumerate(sessions[126:]):
        close = 105.5
        high = 106
        low = 104.5
        if index in {6}:
            high = 110
        elif index == 22:
            high = 108
        elif index == 38:
            high = 107
        if index == 14:
            low = 100
        elif index == 30:
            low = 103
        elif index == 46:
            low = 103.7
        volume = 500 if index >= 50 else 1000
        base.append(
            DailyBar(
                "AAA",
                datetime.combine(session, datetime.min.time(), tzinfo=UTC),
                close,
                high,
                low,
                close,
                volume,
            )
        )
    bars.extend(base)
    return sessions, bars


def test_vcp_identifies_structured_contractions_and_missing_data_is_indeterminate():
    sessions, bars = _vcp_fixture()
    analyzer = VCPAnalyzer(
        VCPConfiguration(prior_advance_sessions=126, consolidation_sessions=60)
    )
    result = analyzer.analyze("AAA", bars, sessions)
    assert result.status is VCPStatus.DETECTED
    assert len(result.contractions) == 3
    assert result.contractions[0].depth_pct > result.contractions[1].depth_pct
    assert result.pivot_price == Decimal("106")
    assert result.confidence is not None
    assert len(result.measurements) == 5

    incomplete = analyzer.analyze("AAA", bars[:-1], sessions)
    assert incomplete.status is VCPStatus.INDETERMINATE
    assert incomplete.confidence is None


def test_complete_non_vcp_history_is_scored_as_no_pattern_not_missing_data():
    sessions, _ = _vcp_fixture()
    bars = [
        DailyBar(
            "AAA",
            datetime.combine(session, datetime.min.time(), tzinfo=UTC),
            100,
            101,
            99,
            100,
            1000,
        )
        for session in sessions
    ]
    result = VCPAnalyzer(
        VCPConfiguration(prior_advance_sessions=126, consolidation_sessions=60)
    ).analyze("AAA", bars, sessions)
    assert result.status is VCPStatus.NOT_DETECTED
    assert result.confidence is not None
    assert result.measurements[2].points == Decimal("0")


def _passing_trend() -> TrendTemplateResult:
    return TrendTemplateResult(
        "AAA",
        date(2025, 1, 6),
        Decimal("100"),
        CriterionStatus.PASS,
        tuple(
            TrendCondition(
                f"condition_{index}",
                CriterionStatus.PASS,
                Decimal("1"),
                Decimal("1"),
                "passed",
            )
            for index in range(8)
        ),
        "passed",
    )


def _passing_rs(industry_percentile: Decimal | None = Decimal("99")):
    return RelativeStrengthResult(
        "AAA",
        CriterionStatus.PASS,
        {"3m": Decimal("20"), "6m": Decimal("30"), "12m": Decimal("40")},
        {"3m": Decimal("5"), "6m": Decimal("10"), "12m": Decimal("15")},
        {"3m": Decimal("15"), "6m": Decimal("20"), "12m": Decimal("25")},
        Decimal("18.5"),
        Decimal("99"),
        10,
        "Technology",
        industry_percentile,
        "passed",
    )


def _passing_vcp():
    return replace(
        VCPAnalyzer().analyze("AAA", (), ()),
        status=VCPStatus.DETECTED,
        confidence=Decimal("80"),
        pivot_price=Decimal("100"),
    )


def _passing_market():
    return MarketConditionsResult(
        CriterionStatus.PASS,
        tuple(
            TrendCondition(
                f"market_{index}",
                CriterionStatus.PASS,
                Decimal("2"),
                Decimal("1"),
                "passed",
            )
            for index in range(3)
        ),
        "passed",
    )


def test_technical_score_uses_fixed_weights_bonus_and_keeps_incomplete_scores_explicit():
    evaluator = TechnicalScoreCalculator()
    complete = evaluator.calculate(
        _passing_trend(),
        _passing_rs(),
        _passing_vcp(),
        ScoreComponent("entry_setup_quality", Decimal("20"), Decimal("20"), True, "ok", {}),
        _passing_market(),
    )
    assert complete.score == Decimal("97")
    assert complete.high_relative_strength_bonus == Decimal("2")

    incomplete = evaluator.calculate(
        _passing_trend(),
        _passing_rs(industry_percentile=None),
        _passing_vcp(),
        ScoreComponent("entry_setup_quality", Decimal("20"), Decimal("20"), True, "ok", {}),
        _passing_market(),
    )
    assert incomplete.score is None
    assert not incomplete.complete
    assert "relative_strength" in incomplete.explanation


def test_fundamental_hard_gates_cannot_be_offset_by_a_high_technical_score():
    names = (
        "quarterly_eps_growth_yoy",
        "quarterly_revenue_growth_yoy",
        "annual_eps_growth",
        "roe",
        "eps_growth_acceleration",
        "two_consecutive_quarters_growth",
        "earnings_surprises",
    )
    criteria = tuple(
        FundamentalCriterionResult(
            name,
            CriterionStatus.PASS,
            Decimal("100"),
            Decimal("25"),
            (),
            "fixture",
            "passed",
        )
        for name in names
    )
    technical_score = TechnicalScoreCalculator().calculate(
        _passing_trend(),
        _passing_rs(),
        _passing_vcp(),
        ScoreComponent("entry_setup_quality", Decimal("20"), Decimal("20"), True, "ok", {}),
        _passing_market(),
    )
    assert technical_score.score == Decimal("97")
    universe = UniverseEligibility(
        "AAA",
        CriterionStatus.PASS,
        (),
        MarketCapCategory.UNKNOWN,
        "Technology",
        "test-classifier",
        "classification:AAA",
        "passed",
    )
    freshness = DataFreshness(
        CriterionStatus.PASS,
        date(2025, 1, 6),
        date(2025, 1, 6),
        None,
        (),
        (),
        (),
        (),
        None,
    )
    common = {
        "symbol": "AAA",
        "scanned_at": NOW,
        "cik": "0000000001",
        "company_identifier": CompanyIdentifier(
            "AAA", "0000000001", "test-cik-map", "AAA:2025", NOW
        ),
        "asset": _asset("AAA"),
        "classification": _classification("AAA"),
        "universe": universe,
        "fundamental_result": None,
        "fundamental_criteria": criteria,
        "trend": _passing_trend(),
        "relative_strength": _passing_rs(),
        "vcp": _passing_vcp(),
        "technical_score": technical_score,
        "freshness": freshness,
        "minimum_rs": Decimal("80"),
        "minimum_score": Decimal("75"),
    }
    passing = _build_candidate(**common)
    assert passing.status is CandidateStatus.QUALIFIED

    failed_criteria = (
        replace(criteria[0], status=CriterionStatus.FAIL),
        *criteria[1:],
    )
    rejected = _build_candidate(
        **{**common, "fundamental_criteria": failed_criteria}
    )
    assert rejected.status is CandidateStatus.REJECTED
    assert rejected.technical_score.score == Decimal("97")
    assert rejected.failed_requirements == ("fundamental.quarterly_eps_growth_yoy",)


class _AssetProvider:
    def __init__(self, assets, retrieved_at=NOW, *, complete=True, issues=()):
        self.batch = UniverseAssetBatch(
            tuple(assets),
            retrieved_at,
            complete,
            tuple(issues),
        )

    def get_assets(self):
        return self.batch


class _FailingMarketData:
    def get_daily_bars(self, symbols, start, end):
        raise ConnectionError("provider unavailable")


def _bars_for_pipeline(*, omit_latest_symbol: str | None = None):
    sessions = sorted(
        completed_trading_sessions(
            date(2023, 12, 1),
            date(2025, 1, 6),
            now=NOW,
        )
    )
    bars: list[DailyBar] = []
    for symbol, initial, slope in (
        ("AAA", 50.0, 0.15),
        ("BBB", 40.0, 0.25),
        ("SPY", 300.0, 0.2),
    ):
        for index, session in enumerate(sessions):
            if symbol == omit_latest_symbol and session == sessions[-1]:
                continue
            close = initial + slope * index
            bars.append(
                DailyBar(
                    symbol,
                    datetime.combine(session, datetime.min.time(), tzinfo=UTC),
                    close,
                    close + 1,
                    close - 1,
                    close,
                    500_000,
                )
            )
    return bars


def _pipeline(
    tmp_path,
    *,
    omit_latest_symbol=None,
    market_data=None,
    asset_complete=True,
):
    database = SQLiteDatabase(f"sqlite:///{tmp_path / 'analysis.sqlite'}")
    candles = SQLiteHistoricalCandleRepository(
        database,
        dataset_configuration=DATA_CONFIGURATION,
    )
    bars = _bars_for_pipeline(omit_latest_symbol=omit_latest_symbol)
    candles.upsert_many(bars, configuration=DATA_CONFIGURATION)
    assets = (
        _asset("AAA", exchange="NASDAQ"),
        _asset("BBB", exchange="NYSE"),
    )
    scan_repository = SQLiteAnalysisScanRepository(database)
    pipeline = StockAnalysisPipeline(
        _AssetProvider(
            assets,
            complete=asset_complete,
            issues=() if asset_complete else ("Partial test asset directory.",),
        ),
        candles,
        scan_repository,
        market_data_client=market_data,
        now_provider=lambda: NOW,
    )
    classifications = {
        "AAA": _classification("AAA", industry="Technology"),
        "BBB": _classification("BBB", industry="Healthcare"),
    }
    identities = {
        "AAA": CompanyIdentifier(
            "AAA", "0000000001", "test-cik-map", "AAA:2025", NOW
        ),
        "BBB": CompanyIdentifier(
            "BBB", "0000000002", "test-cik-map", "BBB:2025", NOW
        ),
    }
    return pipeline, scan_repository, classifications, identities


def test_pipeline_scan_is_point_in_time_persisted_and_reproducible(tmp_path):
    pipeline, repository, classifications, identities = _pipeline(tmp_path)
    first = pipeline.scan(
        watchlist=["AAA", "BBB"],
        classifications=classifications,
        company_identifiers=identities,
    )
    second = pipeline.scan(
        watchlist=["AAA", "BBB"],
        classifications=classifications,
        company_identifiers=identities,
    )

    assert first.scan_id == second.scan_id
    assert first.status.value == "PARTIAL"
    assert all(candidate.status.value != "QUALIFIED" for candidate in first.candidates)
    assert all("not consolidated" in candidate.vcp.explanation for candidate in first.candidates)
    assert all(candidate.technical_score.score is None for candidate in first.candidates)
    assert all(
        len(candidate.fundamental_criteria) == 7
        and all(
            item.status is CriterionStatus.INDETERMINATE
            for item in candidate.fundamental_criteria
        )
        for candidate in first.candidates
    )
    persisted = repository.get_scan(first.scan_id)
    assert persisted is not None
    assert persisted.input_bars == first.input_bars
    assert persisted.input_hash
    assert '"company_identifier"' in persisted.result_payload
    latest = repository.get_latest_scan()
    assert latest is not None
    assert latest.scan_id == first.scan_id
    assert repository.get_latest_scan(NOW - timedelta(days=1)) is None


def test_historical_scan_does_not_use_future_listings_identities_or_candles(tmp_path):
    pipeline, _, classifications, identities = _pipeline(tmp_path)
    historical_cutoff = NOW - timedelta(days=1)
    result = pipeline.scan(
        as_of=historical_cutoff,
        watchlist=["AAA"],
        classifications=classifications,
        company_identifiers=identities,
    )
    candidate = result.candidates[0]
    assert all(bar.timestamp.date() <= date(2025, 1, 3) for bar in result.input_bars)
    assert candidate.asset is None
    assert candidate.classification is None
    assert candidate.company_identifier is None
    assert candidate.cik is None
    assert candidate.universe.status is CriterionStatus.INDETERMINATE
    assert any("asset directory" in issue for issue in result.issues)


def test_pipeline_preserves_partial_market_data_failure(tmp_path):
    pipeline, _, classifications, identities = _pipeline(
        tmp_path,
        omit_latest_symbol="AAA",
        market_data=_FailingMarketData(),
    )
    result = pipeline.scan(
        watchlist=["AAA"],
        classifications=classifications,
        company_identifiers=identities,
    )
    candidate = result.candidates[0]
    assert result.status.value == "PARTIAL"
    assert candidate.freshness.status is CriterionStatus.INDETERMINATE
    assert any("market-data retrieval failed" in issue for issue in result.issues)


def test_incomplete_full_universe_does_not_assign_optimistic_rs_percentiles(tmp_path):
    pipeline, _, classifications, identities = _pipeline(
        tmp_path,
        asset_complete=False,
    )
    result = pipeline.scan(
        classifications=classifications,
        company_identifiers=identities,
    )
    assert result.status.value == "PARTIAL"
    assert {candidate.symbol for candidate in result.candidates} == {"AAA", "BBB"}
    assert all(
        candidate.relative_strength.status is CriterionStatus.INDETERMINATE
        for candidate in result.candidates
    )
    assert all(candidate.status.value != "QUALIFIED" for candidate in result.candidates)
