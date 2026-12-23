from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

from swing_trader.analysis.market_regime import MarketRegimeAssessment, Regime
from swing_trader.data.historical_bars import DailyBar
from swing_trader.fundamentals.models import CriterionStatus
from swing_trader.risk import (
    AccountSnapshot, ConstructionPolicy, CandidateTradeWorkflow, EarningsRecord,
    PortfolioRiskAssessment, PortfolioRiskState, SQLiteTradeDecisionRepository,
)
from swing_trader.storage import SQLiteDatabase

NOW = datetime(2025, 1, 10, 22, tzinfo=timezone.utc)


def test_candidate_scan_workflow_persists_hypothetical_proposal(tmp_path):
    bars = tuple(DailyBar("XYZ", datetime(2025, 1, day, 21, tzinfo=timezone.utc), 98, 100, 97, 99, 900)
                 for day in (6, 7, 8, 9)) + (DailyBar("XYZ", NOW, 100, 103, 99, 101, 1500),)
    candidate = SimpleNamespace(
        symbol="XYZ", status=SimpleNamespace(value="QUALIFIED"),
        fundamental_result=SimpleNamespace(qualifies=True),
        trend_template=SimpleNamespace(qualified=True), relative_strength=SimpleNamespace(qualified=True),
        technical_score=SimpleNamespace(complete=True, score=Decimal("80")),
        vcp=SimpleNamespace(pivot_price=Decimal("100")),
        universe=SimpleNamespace(eligible=True), classification=SimpleNamespace(industry="Technology"),
        freshness=SimpleNamespace(status=CriterionStatus.PASS),
    )
    scan = SimpleNamespace(scan_id="scan-1", as_of=NOW, session_date=date(2025, 1, 10),
                           candidates=(candidate,), input_bars=bars)
    scans = SimpleNamespace(get_scan=lambda key: SimpleNamespace(as_of=NOW) if key == "scan-1" else None)
    decisions = SQLiteTradeDecisionRepository(SQLiteDatabase(f"sqlite:///{tmp_path / 'workflow.db'}"))
    workflow = CandidateTradeWorkflow(scans, decisions,
        ConstructionPolicy(minimum_portfolio_risk_policy_configured=True))
    regime = MarketRegimeAssessment(NOW, Regime.FAVORABLE, Decimal("0.5"), (), "STRONG", "NORMAL", (), "ok")
    portfolio = PortfolioRiskAssessment(PortfolioRiskState(date(2025, 1, 10), Decimal("10000"), Decimal("10000")),
        False, False, True, (), True, Decimal("0"), Decimal("0"))
    account = AccountSnapshot(NOW, Decimal("10000"), Decimal("5000"), 0, 0, (), True)
    result = workflow.propose(scan, candidate, regime=regime, account=account,
        earnings=(EarningsRecord("XYZ", date(2025, 2, 5), "BMO", "fixture", "earn-1", True),),
        portfolio=portfolio, average_volume_50=Decimal("1000"), atr_14=Decimal("2"))
    assert result.proposal.actionable and result.proposal.hypothetical_only
    assert decisions.get(result.proposal_id)["kind"] == "proposal"
    assert decisions.find(symbol="XYZ", scan_id="scan-1")
