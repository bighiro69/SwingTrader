from datetime import datetime, timedelta, timezone
from decimal import Decimal

from swing_trader.data.historical_bars import DailyBar
from swing_trader.storage import SQLiteDatabase, SQLiteTraderIntelligenceRepository
from swing_trader.trader_intelligence import (
    INITIAL_TRADERS, InternalCandidate, ObservationKind, ResearchVariant, SignalType,
    TraderIntelligenceService, TraderObservation, TraderRegistry, VerificationStatus,
)
from swing_trader.trader_intelligence.service import make_observation_id

UTC = timezone.utc
SIGNAL_AT = datetime(2025, 1, 6, 21, 0, tzinfo=UTC)


def _obs(trader="mark_minervini", *, published_at=SIGNAL_AT - timedelta(hours=1),
         signal=SignalType.BREAKOUT, origin="setup-1", kind=ObservationKind.WATCHLIST_CANDIDATE):
    values = {"trader_id": trader, "source_id": "feed:123", "source_url": "https://example.test/post/123",
        "published_at": published_at, "retrieved_at": SIGNAL_AT + timedelta(days=1),
        "symbol": "XYZ", "instrument_id": "CUSIP:test", "signal_type": signal,
        "observation_kind": kind, "actual_trade_explicit": kind is ObservationKind.ACTUAL_DISCLOSED_TRADE,
        "verification_status": VerificationStatus.SOURCE_VERIFIED,
        "publication_time_verified": True, "underlying_signal_id": origin}
    return TraderObservation(make_observation_id(values), **values)


def test_comparison_is_asof_deduplicated_and_observation_only():
    candidate = InternalCandidate("candidate-1", "XYZ", "BREAKOUT", SIGNAL_AT,
        "FAVORABLE", Decimal("100"))
    obs = (_obs(), _obs(published_at=SIGNAL_AT - timedelta(minutes=30)),
        _obs("brian_shannon", signal=SignalType.PULLBACK, origin="separate"),
        _obs("kristjan_kullamagi", published_at=SIGNAL_AT + timedelta(minutes=5), origin="late"))
    bars = tuple(DailyBar("XYZ", datetime(2025, 1, day, 21, tzinfo=UTC), 100, high, low, close, 1000)
        for day, high, low, close in ((6, 101, 99, 100), (7, 105, 98, 104),
            (8, 108, 101, 107), (9, 106, 100, 102)))

    comparisons, summaries = TraderIntelligenceService().compare(run_id="run-1",
        candidates=(candidate,), observations=obs, bars_by_symbol={"XYZ": bars}, horizon_sessions=2)

    summary = summaries[0]
    assert summary.overlap
    assert summary.independent_trader_count == 2
    assert summary.observation_count == 2
    assert summary.strategy_agreement_count == 1
    late = next(item for item in comparisons if item.trader_id == "kristjan_kullamagi")
    assert not late.usable_for_asof_variant
    assert late.subsequent_return_pct is not None
    assert late.maximum_favorable_excursion_pct is not None
    assert "not the trader's return" in late.outcome_limitation
    ordered = TraderIntelligenceService.variant_candidates(ResearchVariant.TRADER_OVERLAP_FILTER,
        (candidate,), summaries)
    assert ordered == (candidate,)
    assert TraderIntelligenceService.variant_candidates(ResearchVariant.BASELINE,
        (candidate,), ()) == (candidate,)


def test_unverified_timestamp_is_never_usable_and_actual_trade_is_explicit():
    from dataclasses import replace
    original = _obs()
    unverified = replace(original, publication_time_verified=False,
        verification_status=VerificationStatus.PUBLICATION_TIME_UNVERIFIED)
    candidate = InternalCandidate("c", "XYZ", "BREAKOUT", SIGNAL_AT, "MIXED", Decimal("100"))
    _, summaries = TraderIntelligenceService().compare(run_id="r", candidates=(candidate,),
        observations=(unverified,), bars_by_symbol={})
    assert not summaries[0].overlap


def test_observation_persistence_is_append_only_and_comparisons_are_queryable(tmp_path):
    repo = SQLiteTraderIntelligenceRepository(SQLiteDatabase(f"sqlite:///{tmp_path / 'intel.sqlite'}"))
    repo.persist_profiles(TraderRegistry().all())
    obs = _obs(kind=ObservationKind.ACTUAL_DISCLOSED_TRADE)
    assert repo.persist_observation(obs)
    assert not repo.persist_observation(obs)
    assert repo.get_observations(symbol="xyz")[0] == obs
    candidate = InternalCandidate("candidate-1", "XYZ", "BREAKOUT", SIGNAL_AT,
        "FAVORABLE", Decimal("100"))
    comps, _ = TraderIntelligenceService().compare(run_id="run-1", candidates=(candidate,),
        observations=repo.get_observations(), bars_by_symbol={})
    repo.persist_comparisons(comps)
    assert repo.comparisons_for_run("run-1") == comps
    assert len(INITIAL_TRADERS) == 4
