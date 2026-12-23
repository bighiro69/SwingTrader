from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import gzip
import hashlib
import json
from typing import TYPE_CHECKING

from swing_trader.storage.sqlite import SQLiteDatabase, StorageError

if TYPE_CHECKING:
    from swing_trader.analysis.models import AnalysisScanResult
    from swing_trader.data.historical_bars import DailyBar


class AnalysisScanStorageError(StorageError):
    """An analysis scan could not be stored or verified."""


@dataclass(frozen=True)
class PersistedAnalysisScan:
    scan_id: str
    scanned_at: datetime
    as_of: datetime
    status: ScanStatus
    result_payload: str
    input_bars: tuple[DailyBar, ...]
    input_hash: str


class SQLiteAnalysisScanRepository:
    """Append-only storage for explainable scan outputs and their exact candle inputs."""

    def __init__(self, database: SQLiteDatabase) -> None:
        self._database = database
        self._database.initialize()
        with self._database.transaction() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS analysis_scan_results (
                    scan_id TEXT PRIMARY KEY,
                    scanned_at TEXT NOT NULL,
                    as_of TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('COMPLETE', 'PARTIAL', 'FAILURE')),
                    result_payload TEXT NOT NULL,
                    inputs_gzip BLOB NOT NULL,
                    inputs_hash TEXT NOT NULL,
                    UNIQUE (scan_id, inputs_hash)
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_analysis_scans_as_of
                ON analysis_scan_results(as_of, scanned_at)
                """
            )

    def persist_scan(self, result: AnalysisScanResult) -> None:
        from swing_trader.analysis.serialization import (
            input_bars_hash,
            scan_key,
            serialize_input_bars,
            serialize_scan,
        )

        expected_key = scan_key(result)
        if result.scan_id != expected_key:
            raise AnalysisScanStorageError(
                "Scan ID does not match the scan outputs and candle inputs."
            )
        result_payload = serialize_scan(result)
        input_payload = serialize_input_bars(result.input_bars)
        inputs_hash = hashlib.sha256(input_payload.encode("utf-8")).hexdigest()
        compressed_inputs = gzip.compress(input_payload.encode("utf-8"), mtime=0)
        values = (
            result.scan_id,
            _utc_isoformat(result.scanned_at),
            _utc_isoformat(result.as_of),
            result.status.value,
            result_payload,
            compressed_inputs,
            inputs_hash,
        )
        with self._database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO analysis_scan_results (
                    scan_id, scanned_at, as_of, status, result_payload,
                    inputs_gzip, inputs_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                values,
            )
            row = connection.execute(
                """
                SELECT scanned_at, as_of, status, result_payload, inputs_hash
                FROM analysis_scan_results WHERE scan_id = ?
                """,
                (result.scan_id,),
            ).fetchone()
            if row is None or tuple(row) != (
                values[1],
                values[2],
                values[3],
                values[4],
                values[6],
            ):
                raise AnalysisScanStorageError(
                    "Conflicting data for an existing scan ID; no records were changed."
                )
            if cursor.rowcount == 0:
                stored = connection.execute(
                    "SELECT inputs_gzip FROM analysis_scan_results WHERE scan_id = ?",
                    (result.scan_id,),
                ).fetchone()
                if stored is None or bytes(stored["inputs_gzip"]) != compressed_inputs:
                    raise AnalysisScanStorageError(
                        "Existing scan candle inputs differ; no records were changed."
                    )

    def get_scan(self, scan_id: str) -> PersistedAnalysisScan | None:
        from swing_trader.analysis.models import ScanStatus
        from swing_trader.analysis.serialization import (
            deserialize_input_bars,
            input_bars_hash,
        )
        from swing_trader.data.historical_bars import DailyBar

        if not scan_id.strip():
            raise ValueError("scan_id must not be empty")
        with self._database.connection() as connection:
            row = connection.execute(
                """
                SELECT scan_id, scanned_at, as_of, status, result_payload,
                       inputs_gzip, inputs_hash
                FROM analysis_scan_results
                WHERE scan_id = ?
                """,
                (scan_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            input_payload = gzip.decompress(bytes(row["inputs_gzip"])).decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise AnalysisScanStorageError(
                "Stored analysis inputs are unreadable."
            ) from exc
        actual_hash = hashlib.sha256(input_payload.encode("utf-8")).hexdigest()
        if actual_hash != row["inputs_hash"]:
            raise AnalysisScanStorageError("Stored analysis input hash does not match.")
        bars = deserialize_input_bars(input_payload)
        try:
            payload = json.loads(row["result_payload"])
            if payload.get("scan_id") != row["scan_id"]:
                raise ValueError("payload scan ID does not match")
            if input_bars_hash(bars) != row["inputs_hash"]:
                raise ValueError("input candle hash does not match")
            payload["scan_id"] = ""
            canonical_payload = json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            )
            expected_scan_id = hashlib.sha256(
                f"{canonical_payload}:{row['inputs_hash']}".encode("utf-8")
            ).hexdigest()
            if expected_scan_id != row["scan_id"]:
                raise ValueError("stored scan payload does not match its scan ID")
        except (AttributeError, json.JSONDecodeError, ValueError) as exc:
            raise AnalysisScanStorageError(
                "Stored analysis scan provenance is inconsistent."
            ) from exc
        return PersistedAnalysisScan(
            scan_id=row["scan_id"],
            scanned_at=_parse_utc(row["scanned_at"]),
            as_of=_parse_utc(row["as_of"]),
            status=ScanStatus(row["status"]),
            result_payload=row["result_payload"],
            input_bars=bars,
            input_hash=row["inputs_hash"],
        )

    def get_latest_scan(
        self,
        as_of: datetime | None = None,
    ) -> PersistedAnalysisScan | None:
        parameters: tuple[str, ...] = ()
        query = """
            SELECT scan_id
            FROM analysis_scan_results
        """
        if as_of is not None:
            if as_of.tzinfo is None or as_of.utcoffset() is None:
                raise ValueError("as_of must be timezone-aware")
            cutoff = _utc_isoformat(as_of)
            query += " WHERE as_of <= ? AND scanned_at <= ?"
            parameters = (cutoff, cutoff)
        query += " ORDER BY scanned_at DESC, scan_id DESC LIMIT 1"
        with self._database.connection() as connection:
            row = connection.execute(query, parameters).fetchone()
        return self.get_scan(row["scan_id"]) if row is not None else None


def _utc_isoformat(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("scan timestamps must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace(
        "+00:00", "Z"
    )


def _parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise AnalysisScanStorageError("Stored scan timestamp is not timezone-aware.")
    return parsed.astimezone(timezone.utc)
