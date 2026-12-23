from datetime import datetime, timedelta, timezone
from decimal import Decimal

from swing_trader.analysis.market_regime import (
    BreadthObservation, IndexMarketCondition, MarketRegimeEngine,
    MarketRegimePolicy, Regime, VIXObservation,
)

UTC = timezone.utc
NOW = datetime(2025, 1, 10, 22, tzinfo=UTC)


def idx(symbol="SPX", *, price="110", sma50="105", sma200="100", slope50="1", slope200="0.5", at=NOW):
    return IndexMarketCondition(symbol, *map(Decimal, (price, sma50, sma200, slope50, slope200)), at, "fixture", symbol)


def breadth(value="70", at=NOW):
    return BreadthObservation(Decimal(value), at, "fixture", "breadth-1")


def vix(value="15", at=NOW):
    return VIXObservation(Decimal(value), at, "fixture", "vix-1")


def engine():
    return MarketRegimeEngine(MarketRegimePolicy())


_DEFAULT = object()


def assess(indices=None, br=_DEFAULT, volatility=_DEFAULT):
    return engine().assess(NOW, tuple(indices or (idx(), idx("NDX"))), breadth() if br is _DEFAULT else br,
                           vix() if volatility is _DEFAULT else volatility)


def test_favorable_risk_and_index_mix():
    assert assess().classification is Regime.FAVORABLE
    assert assess().permitted_risk_pct == Decimal("0.50")
    assert assess((idx(), idx("NDX", price="102", sma50="105"))).classification is Regime.CAUTIOUS


def test_weak_breadth_vix_and_unfavorable_index():
    assert assess(br=breadth("39")).classification is Regime.CAUTIOUS
    assert assess(volatility=vix("25")).vix_status == "ELEVATED"
    assert assess(volatility=vix("31")).vix_status == "HIGH"
    assert assess((idx(price="90"), idx("NDX"))).classification is Regime.UNFAVORABLE


def test_missing_stale_future_and_incomplete_policy_fail_closed():
    assert assess((idx(),)).classification is Regime.INDETERMINATE
    assert assess(br=None).classification is Regime.INDETERMINATE
    assert assess(volatility=None).classification is Regime.INDETERMINATE
    stale = idx(at=NOW - timedelta(days=4))
    assert assess((stale, idx("NDX"))).classification is Regime.INDETERMINATE
    future = idx(at=NOW + timedelta(seconds=1))
    assert assess((future, idx("NDX"))).classification is Regime.INDETERMINATE
    incomplete = MarketRegimeEngine(MarketRegimePolicy()).assess(NOW, (idx(), idx("NDX")), breadth(), vix())
    assert incomplete.classification is Regime.FAVORABLE


def test_risk_mapping_and_append_only_persistence(tmp_path):
    from swing_trader.storage import SQLiteDatabase, SQLiteMarketRegimeRepository

    cautious = assess((idx(), idx("NDX", price="102", sma50="105")))
    unfavorable = assess((idx(price="90"), idx("NDX")))
    assert cautious.permitted_risk_pct == Decimal("0.25")
    assert unfavorable.permitted_risk_pct == Decimal("0")
    repository = SQLiteMarketRegimeRepository(SQLiteDatabase(f"sqlite:///{tmp_path / 'regimes.db'}"))
    key = repository.persist(cautious)
    assert repository.get(key)["classification"] == "CAUTIOUS"


def test_sip_proxy_configuration_uses_spy_qqq_but_keeps_breadth_and_vix_mandatory():
    policy = MarketRegimePolicy(reference_configuration="sip_proxy_research")
    proxy_engine = MarketRegimeEngine(policy)
    spy = idx("SPY")
    qqq = idx("QQQ", price="108")
    proxy = proxy_engine.assess(NOW, (spy, qqq), None, None)
    assert proxy.classification is Regime.INDETERMINATE
    assert proxy.reference_configuration == "sip_proxy_research" and proxy.research_only
    assert "proxy: SPY" in proxy.index_assessments[0].symbol
    assert "missing breadth observation" in proxy.data_quality
    assert "missing VIX observation" in proxy.data_quality
    complete = proxy_engine.assess(NOW, (spy, qqq), breadth(), vix())
    assert complete.classification is Regime.FAVORABLE
    assert complete.permitted_risk_pct == Decimal("0.50")
    # Exact inputs cannot silently stand in for the explicitly selected proxies.
    mismatch = proxy_engine.assess(NOW, (idx("SPX"), idx("NDX")), breadth(), vix())
    assert mismatch.classification is Regime.INDETERMINATE
    mixed = proxy_engine.assess(NOW, (spy, qqq, idx("SPX")), breadth(), vix())
    assert mixed.classification is Regime.INDETERMINATE
    assert any("outside the explicitly selected configuration" in issue for issue in mixed.data_quality)


def test_proxy_configuration_is_persisted_explicitly(tmp_path):
    from swing_trader.storage import SQLiteDatabase, SQLiteMarketRegimeRepository
    result = MarketRegimeEngine(MarketRegimePolicy(reference_configuration="sip_proxy_research")) \
        .assess(NOW, (idx("SPY"), idx("QQQ")), breadth(), vix())
    repository = SQLiteMarketRegimeRepository(SQLiteDatabase(f"sqlite:///{tmp_path / 'proxy.db'}"))
    stored = repository.get(repository.persist(result))
    assert stored["reference_configuration"] == "sip_proxy_research"
    assert stored["research_only"] is True

