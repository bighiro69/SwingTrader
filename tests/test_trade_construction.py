from datetime import datetime, timezone
from decimal import Decimal

from swing_trader.analysis.market_regime import MarketRegimeAssessment, Regime
from swing_trader.risk import AccountSnapshot, ConstructionPolicy, EntryEvidence, EntryStrategy, TradeProposalService

NOW = datetime(2025, 1, 10, tzinfo=timezone.utc)


def case(*, regime=Regime.FAVORABLE, volume="150", qualified=True):
    market = MarketRegimeAssessment(NOW, regime, Decimal("0.50") if regime is Regime.FAVORABLE else Decimal("0"), (), "STRONG", "NORMAL", (), "fixture")
    evidence = EntryEvidence("XYZ", EntryStrategy.BREAKOUT, NOW, Decimal("101"), Decimal("100"), Decimal("98"), Decimal("2"), Decimal("1000"), Decimal(volume) * 10, True, qualified, "fixture", "1")
    account = AccountSnapshot(NOW, Decimal("10000"), Decimal("5000"), 2, 0, (("Technology", 0),), True)
    return TradeProposalService(ConstructionPolicy(minimum_portfolio_risk_policy_configured=True)).propose(evidence, market, account, industry="Technology", fundamental_pass=True,
        trend_pass=True, relative_strength_pass=True, score=Decimal("80"), earnings_clear=True,
        portfolio_risk_clear=True)


def test_hypothetical_proposal_and_rejected_trade():
    accepted = case()
    assert accepted.actionable and accepted.hypothetical_only
    assert accepted.quantity_approved > 0 and accepted.stop < accepted.entry
    assert accepted.exit_2r_quantity + accepted.exit_3r_quantity + accepted.trailing_quantity == accepted.quantity_approved
    rejected = case(volume="110")
    assert not rejected.actionable
    assert any(name == "volume" and not passed for name, passed, _ in rejected.gates)


def test_zero_risk_blocks_proposal():
    proposal = case(regime=Regime.UNFAVORABLE)
    assert not proposal.actionable and proposal.quantity_approved == 0
