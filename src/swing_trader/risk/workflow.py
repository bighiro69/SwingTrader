"""Candidate scan to auditable hypothetical trade proposal orchestration."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
from typing import Protocol

from swing_trader.analysis.models import AnalysisScanResult, CandidateAnalysis
from swing_trader.analysis.market_regime import MarketRegimeAssessment, Regime
from swing_trader.risk.portfolio import EarningsCalendar, EarningsRecord, PortfolioRiskAssessment
from swing_trader.risk.trade_construction import (
    AccountSnapshot, ConstructionPolicy, EntrySignalEngine, EntryStrategy,
    Proposal, TradeProposalService,
)
from swing_trader.storage.sqlite import SQLiteDatabase


class ScanReader(Protocol):
    def get_scan(self, scan_id: str): ...


@dataclass(frozen=True)
class WorkflowResult:
    proposal_id: str
    scan_id: str
    symbol: str
    proposal: Proposal
    evidence: dict


class SQLiteTradeDecisionRepository:
    """Append-only signals, proposals, and revalidation outcomes."""
    def __init__(self, database: SQLiteDatabase):
        self.db = database
        database.initialize()
        with database.transaction() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS trade_decisions (id TEXT PRIMARY KEY, kind TEXT NOT NULL, symbol TEXT NOT NULL, scan_id TEXT, decided_at TEXT NOT NULL, payload TEXT NOT NULL)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_trade_decisions_symbol_time ON trade_decisions(symbol, decided_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_trade_decisions_scan ON trade_decisions(scan_id)")

    def append(self, kind: str, symbol: str, scan_id: str | None, decided_at: datetime, value: dict) -> str:
        payload = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
        key = hashlib.sha256(f"{kind}:{symbol}:{scan_id}:{decided_at.isoformat()}:{payload}".encode()).hexdigest()
        with self.db.transaction() as conn:
            conn.execute("INSERT OR IGNORE INTO trade_decisions VALUES (?, ?, ?, ?, ?, ?)", (key, kind, symbol, scan_id, decided_at.isoformat(), payload))
        return key

    def get(self, decision_id: str) -> dict | None:
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM trade_decisions WHERE id=?", (decision_id,)).fetchone()
        return dict(row) if row else None

    def find(self, *, symbol: str | None = None, scan_id: str | None = None,
             start: datetime | None = None, end: datetime | None = None) -> tuple[dict, ...]:
        clauses, args = [], []
        for field, value in (("symbol", symbol), ("scan_id", scan_id), ("decided_at >=", start.isoformat() if start else None), ("decided_at <=", end.isoformat() if end else None)):
            if value is not None:
                clauses.append(field + ("?" if field.startswith("decided_at") else "=?")); args.append(value)
        query = "SELECT * FROM trade_decisions" + (" WHERE " + " AND ".join(clauses) if clauses else "") + " ORDER BY decided_at, id"
        with self.db.connection() as conn: return tuple(dict(row) for row in conn.execute(query, args))


class CandidateTradeWorkflow:
    def __init__(self, scans: ScanReader, decisions: SQLiteTradeDecisionRepository,
                 policy: ConstructionPolicy = ConstructionPolicy()):
        self.scans, self.decisions, self.policy = scans, decisions, policy
        self.entries = EntrySignalEngine()
        self.proposals = TradeProposalService(policy)
        self.earnings = EarningsCalendar()

    def propose(self, scan: AnalysisScanResult, candidate: CandidateAnalysis, *,
                regime: MarketRegimeAssessment, account: AccountSnapshot,
                earnings: tuple[EarningsRecord, ...], portfolio: PortfolioRiskAssessment,
                strategy: EntryStrategy = EntryStrategy.BREAKOUT,
                sma10: Decimal | None = None, sma20: Decimal | None = None,
                average_volume_50: Decimal | None = None, atr_14: Decimal | None = None,
                risk_capacity: Decimal | None = None,
                capital_capacity: Decimal | None = None,
                duplicate_entry: bool = False,
                data_quality_clear: bool = True,
                data_quality_note: str | None = None) -> WorkflowResult:
        if scan.scan_id == "" or candidate not in scan.candidates:
            raise ValueError("candidate must belong to a persisted scan result")
        persisted = self.scans.get_scan(scan.scan_id)
        if persisted is None:
            raise ValueError("analysis scan must be persisted before trade construction")
        if persisted.as_of != scan.as_of:
            raise ValueError("persisted scan timestamp does not match supplied scan")
        bars = tuple(bar for bar in scan.input_bars if bar.symbol.upper() == candidate.symbol.upper() and bar.timestamp <= scan.as_of)
        if strategy is EntryStrategy.BREAKOUT:
            detected = self.entries.detect_breakout(bars, qualified=candidate.status.value == "QUALIFIED",
                atr_14=atr_14, average_volume_50=average_volume_50,
                pivot=candidate.vcp.pivot_price)
        else:
            detected = self.entries.detect_pullback(bars, qualified=candidate.status.value == "QUALIFIED",
                sma10=sma10, sma20=sma20, atr_14=atr_14, average_volume_50=average_volume_50)
        earn = self.earnings.evaluate(candidate.symbol, scan.session_date, earnings)
        fundamental_pass = candidate.fundamental_result is not None and candidate.fundamental_result.qualifies
        trend_pass = candidate.trend_template.qualified
        rs_pass = candidate.relative_strength.qualified
        score = candidate.technical_score.score if candidate.technical_score.complete else None
        if detected.evidence is None:
            # Construct a fail-closed auditable proposal with explicit missing signal evidence.
            from swing_trader.risk.trade_construction import EntryEvidence, SignalStatus
            evidence = EntryEvidence(candidate.symbol, strategy, scan.as_of, Decimal("0"), Decimal("0"), None,
                None, average_volume_50, None, False, candidate.status.value == "QUALIFIED", "analysis_scan", scan.scan_id)
        else:
            # The detector's bar timestamp identifies the candle, but a completed
            # daily signal is not observable until this scan's as-of availability time.
            evidence = replace(detected.evidence, observed_at=scan.as_of)
        approved_regime = regime.classification in {Regime.FAVORABLE, Regime.CAUTIOUS}
        proposal = self.proposals.propose(evidence, regime, account,
            industry=candidate.classification.industry if candidate.classification else None,
            universe_pass=candidate.universe.eligible, fundamental_pass=fundamental_pass,
            trend_pass=trend_pass, relative_strength_pass=rs_pass, score=score,
            earnings_clear=earn.clear, portfolio_risk_clear=not portfolio.block_new_entries and portfolio.exposure_valid,
            other_gates_valid=candidate.freshness.status.value == "PASS" and approved_regime and data_quality_clear,
            risk_capacity=risk_capacity, capital_capacity=capital_capacity,
            duplicate_entry=duplicate_entry)
        decision_time = scan.as_of
        evidence_doc = {
            "detector_status": detected.status.value,
            "detector_reasons": detected.reasons,
            "entry_evidence": asdict(evidence),
            "scan_id": scan.scan_id,
            "candidate_status": candidate.status.value,
            "candidate_failed_requirements": getattr(candidate, "failed_requirements", ()),
            "candidate_indeterminate_requirements": getattr(candidate, "indeterminate_requirements", ()),
            "technical_score": candidate.technical_score.score if candidate.technical_score.complete else None,
            "regime_assessment": asdict(regime),
            "earnings_decision": asdict(earn),
            "earnings_records": tuple(asdict(item) for item in earnings
                if item.symbol.upper() == candidate.symbol.upper()),
            "portfolio_assessment": asdict(portfolio),
            "account_snapshot": asdict(account),
            "risk_capacity": risk_capacity,
            "capital_capacity": capital_capacity,
            "duplicate_entry": duplicate_entry,
            "data_quality_clear": data_quality_clear,
            "data_quality_note": data_quality_note,
            "indicators": {"sma10": sma10, "sma20": sma20,
                "average_volume_50": average_volume_50, "atr_14": atr_14},
            "policy": asdict(self.policy),
        }
        self.decisions.append("signal", candidate.symbol, scan.scan_id, decision_time, evidence_doc)
        proposal_id = self.decisions.append("proposal", candidate.symbol, scan.scan_id, decision_time,
            {"proposal": asdict(proposal), "evidence": evidence_doc})
        return WorkflowResult(proposal_id, scan.scan_id, candidate.symbol, proposal, evidence_doc)

    def revalidate(self, original: WorkflowResult, *, current_price: Decimal,
                   now: datetime, max_age_sessions: int = 3,
                   regime_clear: bool, buying_power_clear: bool,
                   portfolio_clear: bool, earnings_clear: bool, data_fresh: bool) -> bool:
        entry = original.proposal.entry
        valid = (entry is not None and current_price > 0 and now >= original.proposal.decision_at
                 and (current_price - entry) / entry * 100 <= self.policy.breakout_extension_pct
                 and regime_clear and buying_power_clear and portfolio_clear and earnings_clear and data_fresh)
        self.decisions.append("revalidation", original.symbol, original.scan_id, now,
            {"original_proposal_id": original.proposal_id, "valid": valid,
             "current_price": str(current_price), "data_fresh": data_fresh,
             "risk_gates": [regime_clear, buying_power_clear, portfolio_clear, earnings_clear]})
        return valid
