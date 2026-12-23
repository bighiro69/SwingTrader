from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
from typing import Any

UTC = timezone.utc


@dataclass(frozen=True)
class ProviderSnapshot:
    snapshot_id: str
    snapshot_kind: str
    provider: str
    retrieved_at: datetime
    coverage_scope: str
    payload: dict[str, Any]


class SQLiteProviderSnapshotRepository:
    """Append-only persistence for timestamped forward reference-data snapshots."""

    def __init__(self, database_path: str):
        self.database_path = database_path
        with self._connect() as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS provider_snapshots (
                snapshot_id TEXT PRIMARY KEY, snapshot_kind TEXT NOT NULL,
                provider TEXT NOT NULL, retrieved_at TEXT NOT NULL,
                coverage_scope TEXT NOT NULL, payload_json TEXT NOT NULL)""")

    def persist(self, snapshot_kind: str, provider: str, retrieved_at: datetime,
                coverage_scope: str, payload: dict[str, Any]) -> ProviderSnapshot:
        if retrieved_at.tzinfo is None or retrieved_at.utcoffset() is None:
            raise ValueError("retrieved_at must be timezone-aware")
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        material = "|".join((snapshot_kind, provider, retrieved_at.astimezone(UTC).isoformat(), coverage_scope, encoded))
        snapshot = ProviderSnapshot(hashlib.sha256(material.encode()).hexdigest(), snapshot_kind,
            provider, retrieved_at.astimezone(UTC), coverage_scope, payload)
        with self._connect() as connection:
            connection.execute("INSERT OR IGNORE INTO provider_snapshots VALUES (?, ?, ?, ?, ?, ?)",
                (snapshot.snapshot_id, snapshot.snapshot_kind, snapshot.provider,
                 snapshot.retrieved_at.isoformat(), snapshot.coverage_scope, encoded))
        return snapshot

    def list(self, snapshot_kind: str | None = None) -> tuple[ProviderSnapshot, ...]:
        with self._connect() as connection:
            if snapshot_kind:
                rows = connection.execute("SELECT * FROM provider_snapshots WHERE snapshot_kind=? ORDER BY retrieved_at", (snapshot_kind,)).fetchall()
            else:
                rows = connection.execute("SELECT * FROM provider_snapshots ORDER BY retrieved_at").fetchall()
        return tuple(ProviderSnapshot(row[0], row[1], row[2], datetime.fromisoformat(row[3]), row[4], json.loads(row[5])) for row in rows)

    def latest(self, snapshot_kind: str, *, as_of: datetime | None = None) -> ProviderSnapshot | None:
        rows = self.list(snapshot_kind)
        eligible = [item for item in rows if as_of is None or item.retrieved_at <= as_of]
        return eligible[-1] if eligible else None

    def _connect(self):
        return sqlite3.connect(self.database_path)
