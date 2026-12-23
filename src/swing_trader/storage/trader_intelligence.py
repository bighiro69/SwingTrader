from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal
from enum import StrEnum
import json

from swing_trader.storage.sqlite import SQLiteDatabase, StorageError
from swing_trader.trader_intelligence.models import (
    SignalType, TraderComparison, TraderObservation, TraderProfile,
    ObservationKind, VerificationStatus,
)

UTC = timezone.utc


class TraderIntelligenceStorageError(StorageError):
    """Trader intelligence persistence failed or conflicted."""


class SQLiteTraderIntelligenceRepository:
    """Append-only observations and comparison outcomes for dashboard/research use."""
    def __init__(self, database: SQLiteDatabase):
        self.database = database
        self.database.initialize()
        with database.transaction() as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS trader_registry (
                trader_id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at TEXT NOT NULL)""")
            connection.execute("""CREATE TABLE IF NOT EXISTS trader_observations (
                observation_id TEXT PRIMARY KEY, trader_id TEXT NOT NULL,
                dedup_key TEXT NOT NULL, symbol TEXT, usable_at TEXT,
                retrieved_at TEXT NOT NULL, payload TEXT NOT NULL,
                FOREIGN KEY(trader_id) REFERENCES trader_registry(trader_id))""")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_trader_observations_symbol_time ON trader_observations(symbol, usable_at)")
            connection.execute("""CREATE TABLE IF NOT EXISTS trader_comparisons (
                comparison_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, candidate_id TEXT NOT NULL,
                symbol TEXT NOT NULL, trader_id TEXT NOT NULL, usable_for_asof INTEGER NOT NULL,
                market_regime TEXT NOT NULL, external_observation_id TEXT NOT NULL,
                payload TEXT NOT NULL,
                UNIQUE(run_id, candidate_id, external_observation_id))""")

    def persist_profiles(self, profiles: tuple[TraderProfile, ...]) -> None:
        now = datetime.now(UTC).isoformat()
        with self.database.transaction() as connection:
            for profile in profiles:
                payload = _json(asdict(profile))
                connection.execute("INSERT OR IGNORE INTO trader_registry VALUES(?, ?, ?)",
                    (profile.trader_id, payload, now))
                row = connection.execute("SELECT payload FROM trader_registry WHERE trader_id=?",
                    (profile.trader_id,)).fetchone()
                if row is None or row["payload"] != payload:
                    raise TraderIntelligenceStorageError("Conflicting immutable trader profile")

    def persist_observation(self, observation: TraderObservation) -> bool:
        origin_key = observation.underlying_signal_id or "|".join((observation.source_url,
            observation.symbol or "", observation.observation_kind.value,
            observation.published_at.isoformat() if observation.published_at else "unknown"))
        dedup_key = f"{observation.trader_id}|{origin_key}"
        payload = _json(asdict(observation))
        usable = observation.usable_at.isoformat() if observation.usable_at else None
        with self.database.transaction() as connection:
            profile = connection.execute("SELECT 1 FROM trader_registry WHERE trader_id=?",
                (observation.trader_id,)).fetchone()
            if profile is None:
                raise TraderIntelligenceStorageError("Trader profile must be registered before observations")
            cursor = connection.execute("""INSERT OR IGNORE INTO trader_observations
                (observation_id,trader_id,dedup_key,symbol,usable_at,retrieved_at,payload)
                VALUES(?,?,?,?,?,?,?)""", (observation.observation_id, observation.trader_id,
                dedup_key, observation.symbol.upper() if observation.symbol else None, usable,
                observation.retrieved_at.astimezone(UTC).isoformat(), payload))
            row = connection.execute("SELECT observation_id,payload FROM trader_observations WHERE observation_id=?",
                (observation.observation_id,)).fetchone()
            if row is None:
                raise TraderIntelligenceStorageError("Observation insert could not be verified")
            if row["payload"] != payload:
                raise TraderIntelligenceStorageError("Conflicting data for an existing observation ID")
            return cursor.rowcount == 1

    def get_observations(self, *, symbol: str | None = None,
                         as_of: datetime | None = None) -> tuple[TraderObservation, ...]:
        clauses, args = [], []
        if symbol:
            clauses.append("symbol=?")
            args.append(symbol.upper())
        if as_of:
            if as_of.tzinfo is None or as_of.utcoffset() is None:
                raise ValueError("as_of must be timezone-aware")
            clauses.append("(usable_at IS NULL OR usable_at<=?)")
            args.append(as_of.astimezone(UTC).isoformat())
        query = "SELECT payload FROM trader_observations"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY retrieved_at, observation_id"
        with self.database.connection() as connection:
            rows = connection.execute(query, args).fetchall()
        return tuple(_observation_from_json(row["payload"]) for row in rows)

    def persist_comparisons(self, comparisons: tuple[TraderComparison, ...]) -> None:
        with self.database.transaction() as connection:
            for item in comparisons:
                payload = _json(asdict(item))
                values = (item.comparison_id, item.run_id, item.candidate_id, item.symbol,
                    item.trader_id, int(item.usable_for_asof_variant), item.market_regime,
                    item.external_observation_id, payload)
                connection.execute("""INSERT OR IGNORE INTO trader_comparisons
                    (comparison_id,run_id,candidate_id,symbol,trader_id,usable_for_asof,
                     market_regime,external_observation_id,payload) VALUES(?,?,?,?,?,?,?,?,?)""", values)
                row = connection.execute("SELECT payload FROM trader_comparisons WHERE comparison_id=?",
                    (item.comparison_id,)).fetchone()
                if row is None or row["payload"] != payload:
                    raise TraderIntelligenceStorageError("Conflicting immutable trader comparison")

    def comparisons_for_run(self, run_id: str) -> tuple[TraderComparison, ...]:
        with self.database.connection() as connection:
            rows = connection.execute("SELECT payload FROM trader_comparisons WHERE run_id=? ORDER BY symbol,trader_id",
                (run_id,)).fetchall()
        return tuple(_comparison_from_json(row["payload"]) for row in rows)


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, default=lambda item:
        item.isoformat() if isinstance(item, datetime) else item.value if isinstance(item, StrEnum)
        else str(item), separators=(",", ":"))


def _observation_from_json(payload: str) -> TraderObservation:
    row = json.loads(payload)
    for key in ("published_at", "retrieved_at"):
        row[key] = datetime.fromisoformat(row[key]) if row[key] else None
    for key in ("disclosed_entry", "disclosed_stop", "disclosed_target"):
        row[key] = Decimal(row[key]) if row[key] is not None else None
    row["signal_type"] = SignalType(row["signal_type"])
    row["observation_kind"] = ObservationKind(row["observation_kind"])
    row["verification_status"] = VerificationStatus(row["verification_status"])
    row["quality_limitations"] = tuple(row.get("quality_limitations", ()))
    return TraderObservation(**row)


def _comparison_from_json(payload: str) -> TraderComparison:
    row = json.loads(payload)
    for key in ("publication_lag_seconds", "subsequent_return_pct", "maximum_favorable_excursion_pct", "maximum_adverse_excursion_pct"):
        row[key] = Decimal(row[key]) if row[key] is not None else None
    return TraderComparison(**row)
