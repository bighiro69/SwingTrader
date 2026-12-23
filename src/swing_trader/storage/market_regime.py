from __future__ import annotations

import hashlib
import json

from swing_trader.analysis.market_regime import MarketRegimeAssessment
from swing_trader.storage.sqlite import SQLiteDatabase


class SQLiteMarketRegimeRepository:
    """Append-only storage for regime assessments."""

    def __init__(self, database: SQLiteDatabase) -> None:
        self._database = database
        self._database.initialize()
        with database.transaction() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS market_regime_assessments (
                    assessment_id TEXT PRIMARY KEY,
                    as_of TEXT NOT NULL,
                    payload TEXT NOT NULL
                )
            """)

    def persist(self, assessment: MarketRegimeAssessment) -> str:
        payload = json.dumps({
            "as_of": assessment.as_of.isoformat(),
            "classification": assessment.classification.value,
            "permitted_risk_pct": str(assessment.permitted_risk_pct),
            "index_assessments": [vars(item) for item in assessment.index_assessments],
            "breadth_status": assessment.breadth_status,
            "vix_status": assessment.vix_status,
            "data_quality": assessment.data_quality,
            "explanation": assessment.explanation,
            "reference_configuration": assessment.reference_configuration,
            "research_only": assessment.research_only,
        }, sort_keys=True, separators=(",", ":"))
        key = hashlib.sha256(payload.encode()).hexdigest()
        with self._database.transaction() as connection:
            connection.execute("INSERT OR IGNORE INTO market_regime_assessments VALUES (?, ?, ?)",
                               (key, assessment.as_of.isoformat(), payload))
        return key

    def get(self, assessment_id: str) -> dict | None:
        with self._database.connection() as connection:
            row = connection.execute("SELECT payload FROM market_regime_assessments WHERE assessment_id = ?",
                                     (assessment_id,)).fetchone()
        if row is None:
            return None
        payload = row["payload"]
        if hashlib.sha256(payload.encode()).hexdigest() != assessment_id:
            raise ValueError("stored market regime assessment hash does not match")
        return json.loads(payload)
