from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
import sqlite3
from typing import Mapping

from swing_trader.fundamentals.models import (
    CriterionStatus,
    EPSBasis,
    EarningsSurpriseBatch,
    EarningsSurpriseObservation,
    FundamentalCriterionResult,
    FundamentalDataIssue,
    FundamentalFiling,
    FundamentalObservation,
    FundamentalPayload,
    FundamentalQuality,
    FundamentalScreenResult,
    SourceReference,
    SECCompanyData,
)
from swing_trader.storage.repository import (
    EarningsSurpriseIngestSummary,
    FundamentalIngestSummary,
    FundamentalRepository,
)
from swing_trader.storage.sqlite import SQLiteDatabase, StorageError


UTC = timezone.utc


class FundamentalStorageError(StorageError):
    """Fundamental data could not be persisted or read safely."""


class SQLiteFundamentalRepository(FundamentalRepository):
    """Append-only SEC fundamental data repository backed by the shared SQLite DB."""

    def __init__(self, database: SQLiteDatabase) -> None:
        self._database = database
        self._database.initialize()
        with self._database.transaction() as connection:
            for statement in _FUNDAMENTAL_SCHEMA:
                connection.execute(statement)

    def persist_company_data(self, company_data: SECCompanyData) -> FundamentalIngestSummary:
        if not company_data.complete:
            raise FundamentalStorageError(
                "Incomplete SEC company data cannot be persisted as a complete retrieval."
            )
        if any(filing.cik != company_data.cik for filing in company_data.filings):
            raise FundamentalStorageError("Filing CIK does not match company data.")
        if any(item.cik != company_data.cik for item in company_data.observations):
            raise FundamentalStorageError("Observation CIK does not match company data.")
        if any(payload.cik != company_data.cik for payload in company_data.payloads):
            raise FundamentalStorageError("Payload CIK does not match company data.")

        payload_by_hash = {payload.payload_hash: payload for payload in company_data.payloads}
        for filing in company_data.filings:
            if filing.source_payload_hash not in payload_by_hash:
                raise FundamentalStorageError("Filing references an unknown SEC payload.")
        for observation in company_data.observations:
            if observation.source_payload_hash not in payload_by_hash:
                raise FundamentalStorageError("Observation references an unknown SEC payload.")
        for issue in company_data.issues:
            if issue.source_payload_hash is not None and issue.source_payload_hash not in payload_by_hash:
                raise FundamentalStorageError("Issue references an unknown SEC payload.")

        inserted_payloads = existing_payloads = 0
        inserted_filings = existing_filings = 0
        inserted_observations = existing_observations = 0
        inserted_issues = existing_issues = 0

        with self._database.transaction() as connection:
            payload_ids: dict[str, int] = {}
            for payload in company_data.payloads:
                payload_id, inserted = self._insert_payload(connection, payload)
                payload_ids[payload.payload_hash] = payload_id
                if inserted:
                    inserted_payloads += 1
                else:
                    existing_payloads += 1

            for filing in company_data.filings:
                inserted = self._insert_filing(
                    connection,
                    filing,
                    payload_ids[filing.source_payload_hash],
                )
                if inserted:
                    inserted_filings += 1
                else:
                    existing_filings += 1

            for observation in company_data.observations:
                self._validate_observation_filing(connection, observation)
                inserted = self._insert_observation(
                    connection,
                    observation,
                    payload_ids[observation.source_payload_hash],
                )
                if inserted:
                    inserted_observations += 1
                else:
                    existing_observations += 1

            for issue in company_data.issues:
                payload_id = (
                    payload_ids.get(issue.source_payload_hash)
                    if issue.source_payload_hash is not None
                    else None
                )
                inserted = self._insert_issue(
                    connection, company_data.cik, issue, payload_id
                )
                if inserted:
                    inserted_issues += 1
                else:
                    existing_issues += 1

        return FundamentalIngestSummary(
            inserted_payloads=inserted_payloads,
            existing_payloads=existing_payloads,
            inserted_filings=inserted_filings,
            existing_filings=existing_filings,
            inserted_observations=inserted_observations,
            existing_observations=existing_observations,
            inserted_issues=inserted_issues,
            existing_issues=existing_issues,
        )

    @staticmethod
    def _validate_observation_filing(
        connection: sqlite3.Connection,
        observation: FundamentalObservation,
    ) -> None:
        filing = connection.execute(
            """
            SELECT form, filing_date, accepted_at, available_at, availability_method
            FROM fundamental_filings
            WHERE cik = ? AND accession_number = ?
            """,
            (observation.cik, observation.accession_number),
        ).fetchone()
        if filing is None:
            raise FundamentalStorageError(
                "Observation accession has no persisted filing for the same CIK; "
                "no records were changed."
            )
        expected = (
            observation.form,
            observation.filing_date.isoformat(),
            _optional_utc_isoformat(observation.accepted_at),
            _utc_isoformat(observation.available_at),
            observation.availability_method,
        )
        if tuple(filing) != expected:
            labels = ("form", "filing_date", "accepted_at", "available_at", "availability_method")
            mismatched = tuple(label for label, stored, observed in zip(labels, filing, expected)
                if stored != observed)
            raise FundamentalStorageError(
                "Observation filing and availability metadata do not match for "
                f"{observation.accession_number} ({', '.join(mismatched)}); "
                "no records were changed."
            )

    def get_filings(
        self,
        cik: str,
        as_of: datetime,
    ) -> tuple[FundamentalFiling, ...]:
        normalized_cik = _normalize_cik(cik)
        as_of_value = _utc_isoformat(_require_aware(as_of, "as_of"))
        with self._database.connection() as connection:
            rows = connection.execute(
                """
                SELECT f.cik, f.accession_number, f.form, f.filing_date,
                       f.accepted_at, f.available_at, f.availability_method,
                       f.period_of_report, f.primary_document, f.is_amendment,
                       f.retrieved_at, p.payload_hash
                FROM fundamental_filings AS f
                JOIN fundamental_payloads AS p ON p.id = f.source_payload_id
                WHERE f.cik = ? AND f.available_at <= ?
                ORDER BY f.available_at ASC, f.accession_number ASC
                """,
                (normalized_cik, as_of_value),
            ).fetchall()
        return tuple(_row_to_filing(row) for row in rows)

    def get_observations(
        self,
        cik: str,
        as_of: datetime,
        *,
        metric: str | None = None,
    ) -> tuple[FundamentalObservation, ...]:
        normalized_cik = _normalize_cik(cik)
        as_of_value = _utc_isoformat(_require_aware(as_of, "as_of"))
        clauses = ["o.cik = ?", "o.available_at <= ?"]
        parameters: list[object] = [normalized_cik, as_of_value]
        if metric is not None:
            if not metric.strip():
                raise ValueError("metric must not be empty")
            clauses.append("o.metric = ?")
            parameters.append(metric.strip())
        with self._database.connection() as connection:
            rows = connection.execute(
                """
                SELECT o.cik, o.accession_number, o.metric, o.taxonomy, o.tag,
                       o.value, o.unit, o.period_start, o.period_end, o.fiscal_year,
                       o.fiscal_period, o.form, o.filing_date, o.accepted_at,
                       o.available_at, o.availability_method, o.retrieved_at,
                       p.payload_hash, o.accounting_basis, o.eps_basis, o.quality,
                       o.quality_issues, o.frame
                FROM fundamental_observations AS o
                JOIN fundamental_payloads AS p ON p.id = o.source_payload_id
                WHERE """
                + " AND ".join(clauses)
                + " ORDER BY o.period_end ASC, o.available_at ASC, o.accession_number ASC",
                parameters,
            ).fetchall()
        return tuple(_row_to_observation(row) for row in rows)

    def get_payloads(self, cik: str) -> tuple[FundamentalPayload, ...]:
        normalized_cik = _normalize_cik(cik)
        with self._database.connection() as connection:
            rows = connection.execute(
                """
                SELECT cik, endpoint, request_url, retrieved_at, payload_hash, payload_json
                FROM fundamental_payloads
                WHERE cik = ?
                ORDER BY retrieved_at ASC, id ASC
                """,
                (normalized_cik,),
            ).fetchall()
        return tuple(
            FundamentalPayload(
                cik=row["cik"],
                endpoint=row["endpoint"],
                request_url=row["request_url"],
                retrieved_at=_parse_utc(row["retrieved_at"]),
                payload_hash=row["payload_hash"],
                payload_json=row["payload_json"],
            )
            for row in rows
        )

    def get_issues(self, cik: str) -> tuple[FundamentalDataIssue, ...]:
        normalized_cik = _normalize_cik(cik)
        with self._database.connection() as connection:
            rows = connection.execute(
                """
                SELECT i.code, i.message, i.accession_number, i.taxonomy, i.tag,
                       p.payload_hash
                FROM fundamental_data_issues AS i
                LEFT JOIN fundamental_payloads AS p ON p.id = i.source_payload_id
                WHERE i.cik = ?
                ORDER BY i.created_at ASC, i.issue_key ASC
                """,
                (normalized_cik,),
            ).fetchall()
        return tuple(
            FundamentalDataIssue(
                code=row["code"],
                message=row["message"],
                accession_number=row["accession_number"],
                taxonomy=row["taxonomy"],
                tag=row["tag"],
                source_payload_hash=row["payload_hash"],
            )
            for row in rows
        )

    def persist_earnings_surprise_batch(
        self,
        batch: EarningsSurpriseBatch,
    ) -> EarningsSurpriseIngestSummary:
        payload = batch.payload
        if any(
            item.provider != batch.provider
            or item.source_endpoint != payload.endpoint
            or item.source_payload_hash != payload.payload_hash
            or item.retrieved_at != payload.retrieved_at
            for item in batch.observations
        ):
            raise FundamentalStorageError(
                "Earnings observations must match their batch provider and payload provenance."
            )

        inserted_payloads = existing_payloads = 0
        inserted_observations = existing_observations = 0
        inserted_issues = existing_issues = 0
        with self._database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO earnings_surprise_payloads (
                    symbol, provider, endpoint, request_url, retrieved_at,
                    payload_hash, payload_json, complete
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch.symbol.upper(),
                    batch.provider,
                    payload.endpoint,
                    payload.request_url,
                    _utc_isoformat(payload.retrieved_at),
                    payload.payload_hash,
                    payload.payload_json,
                    int(batch.complete),
                ),
            )
            payload_row = connection.execute(
                """
                SELECT id, payload_json, complete
                FROM earnings_surprise_payloads
                WHERE symbol = ? AND provider = ? AND endpoint = ? AND payload_hash = ?
                """,
                (
                    batch.symbol.upper(),
                    batch.provider,
                    payload.endpoint,
                    payload.payload_hash,
                ),
            ).fetchone()
            if (
                payload_row is None
                or payload_row["payload_json"] != payload.payload_json
                or bool(payload_row["complete"]) != batch.complete
            ):
                raise FundamentalStorageError(
                    "Conflicting earnings payload for an existing payload hash."
                )
            if cursor.rowcount == 1:
                inserted_payloads += 1
            else:
                existing_payloads += 1

            payload_id = payload_row["id"]
            for observation in batch.observations:
                inserted = self._insert_earnings_observation(
                    connection, observation, payload_id
                )
                if inserted:
                    inserted_observations += 1
                else:
                    existing_observations += 1
            for issue in batch.issues:
                issue_key = _stable_hash(
                    (
                        batch.symbol.upper(),
                        batch.provider,
                        issue.code,
                        issue.message,
                        issue.accession_number,
                        issue.taxonomy,
                        issue.tag,
                        payload.payload_hash,
                    )
                )
                issue_cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO earnings_surprise_issues (
                        issue_key, symbol, provider, code, message, payload_id
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        issue_key,
                        batch.symbol.upper(),
                        batch.provider,
                        issue.code,
                        issue.message,
                        payload_id,
                    ),
                )
                if issue_cursor.rowcount == 1:
                    inserted_issues += 1
                else:
                    existing_issues += 1

        return EarningsSurpriseIngestSummary(
            inserted_payloads=inserted_payloads,
            existing_payloads=existing_payloads,
            inserted_observations=inserted_observations,
            existing_observations=existing_observations,
            inserted_issues=inserted_issues,
            existing_issues=existing_issues,
        )

    def get_earnings_surprises(
        self,
        symbol: str,
        as_of: datetime,
        *,
        limit: int = 4,
    ) -> tuple[EarningsSurpriseObservation, ...]:
        normalized_symbol = symbol.strip().upper()
        if not normalized_symbol:
            raise ValueError("symbol must not be empty")
        if limit < 1:
            raise ValueError("limit must be positive")
        as_of_value = _utc_isoformat(_require_aware(as_of, "as_of"))
        with self._database.connection() as connection:
            rows = connection.execute(
                """
                SELECT o.symbol, o.reporting_period, o.fiscal_year, o.fiscal_quarter,
                       o.actual_eps, o.consensus_eps, o.eps_basis, o.reported_at,
                       o.publicly_available_at, o.retrieved_at, o.provider,
                       o.source_endpoint, p.payload_hash, o.point_in_time_supported,
                       o.quality, o.quality_issues
                FROM earnings_surprise_observations AS o
                JOIN earnings_surprise_payloads AS p ON p.id = o.payload_id
                WHERE o.symbol = ? AND o.retrieved_at <= ?
                ORDER BY o.reporting_period DESC, o.retrieved_at DESC, o.observation_key
                """,
                (normalized_symbol, as_of_value),
            ).fetchall()

        latest_by_period: dict[str, EarningsSurpriseObservation] = {}
        for row in rows:
            period = row["reporting_period"]
            latest_by_period.setdefault(period, _row_to_earnings_observation(row))
        ordered = sorted(
            latest_by_period.values(),
            key=lambda item: item.reporting_period,
            reverse=True,
        )
        return tuple(ordered[:limit])

    def persist_screen_result(self, result: FundamentalScreenResult) -> None:
        normalized_cik = _normalize_cik(result.cik)
        as_of_value = _utc_isoformat(_require_aware(result.as_of, "as_of"))
        evaluated_at_value = _utc_isoformat(
            _require_aware(result.evaluated_at, "evaluated_at")
        )
        with self._database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO fundamental_screen_results (
                    result_key, cik, symbol, as_of, evaluated_at, qualifies,
                    criterion_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _screen_result_key(result),
                    normalized_cik,
                    result.symbol.upper(),
                    as_of_value,
                    evaluated_at_value,
                    int(result.qualifies),
                    len(result.criteria),
                ),
            )
            row = connection.execute(
                """
                SELECT cik, symbol, as_of, evaluated_at, qualifies, criterion_count
                FROM fundamental_screen_results WHERE result_key = ?
                """,
                (_screen_result_key(result),),
            ).fetchone()
            expected = (
                normalized_cik,
                result.symbol.upper(),
                as_of_value,
                evaluated_at_value,
                int(result.qualifies),
                len(result.criteria),
            )
            if row is None or tuple(row) != expected:
                raise FundamentalStorageError(
                    "Conflicting persisted screen result; no records were changed."
                )
            for ordinal, criterion in enumerate(result.criteria):
                criterion_json = _criterion_json(criterion)
                calculation_key = _stable_hash(
                    (_screen_result_key(result), criterion.name, criterion_json)
                )
                calc_cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO fundamental_calculation_results (
                        calculation_key, result_key, ordinal, name, criterion_json
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        calculation_key,
                        _screen_result_key(result),
                        ordinal,
                        criterion.name,
                        criterion_json,
                    ),
                )
                stored = connection.execute(
                    """
                    SELECT ordinal, name, criterion_json
                    FROM fundamental_calculation_results
                    WHERE result_key = ? AND name = ?
                    """,
                    (_screen_result_key(result), criterion.name),
                ).fetchone()
                if stored is None or tuple(stored) != (
                    ordinal,
                    criterion.name,
                    criterion_json,
                ):
                    raise FundamentalStorageError(
                        "Conflicting persisted criterion calculation; no records were changed."
                    )

    def get_screen_result(
        self,
        cik: str,
        as_of: datetime,
    ) -> FundamentalScreenResult | None:
        normalized_cik = _normalize_cik(cik)
        as_of_value = _utc_isoformat(_require_aware(as_of, "as_of"))
        with self._database.connection() as connection:
            row = connection.execute(
                """
                SELECT result_key, cik, symbol, as_of, evaluated_at, qualifies,
                       criterion_count
                FROM fundamental_screen_results
                WHERE cik = ? AND as_of <= ? AND evaluated_at <= ?
                ORDER BY evaluated_at DESC, as_of DESC, result_key DESC
                LIMIT 1
                """,
                (normalized_cik, as_of_value, as_of_value),
            ).fetchone()
            if row is None:
                return None
            return _load_screen_result(connection, row)

    def get_qualified_candidates(
        self,
        as_of: datetime,
    ) -> tuple[FundamentalScreenResult, ...]:
        as_of_value = _utc_isoformat(_require_aware(as_of, "as_of"))
        with self._database.connection() as connection:
            rows = connection.execute(
                """
                WITH ranked AS (
                    SELECT result_key, qualifies,
                           ROW_NUMBER() OVER (
                               PARTITION BY cik
                               ORDER BY evaluated_at DESC, as_of DESC, result_key DESC
                           ) AS rank
                    FROM fundamental_screen_results
                    WHERE as_of <= ? AND evaluated_at <= ?
                )
                SELECT s.result_key, s.cik, s.symbol, s.as_of, s.evaluated_at,
                       s.qualifies, s.criterion_count
                FROM ranked AS r
                JOIN fundamental_screen_results AS s ON s.result_key = r.result_key
                WHERE r.rank = 1 AND r.qualifies = 1
                ORDER BY s.symbol ASC
                """,
                (as_of_value, as_of_value),
            ).fetchall()
            return tuple(_load_screen_result(connection, row) for row in rows)

    @staticmethod
    def _insert_earnings_observation(
        connection: sqlite3.Connection,
        observation: EarningsSurpriseObservation,
        payload_id: int,
    ) -> bool:
        identity = _earnings_observation_identity(observation)
        observation_key = _stable_hash(identity)
        values = (
            observation.symbol.upper(),
            observation.reporting_period.isoformat(),
            observation.fiscal_year,
            observation.fiscal_quarter,
            str(observation.actual_eps) if observation.actual_eps is not None else None,
            str(observation.consensus_eps)
            if observation.consensus_eps is not None
            else None,
            observation.eps_basis.value,
            _optional_utc_isoformat(observation.reported_at),
            _optional_utc_isoformat(observation.publicly_available_at),
            _utc_isoformat(observation.retrieved_at),
            observation.provider,
            observation.source_endpoint,
            int(observation.point_in_time_supported),
            observation.quality.value,
            json.dumps(observation.quality_issues, separators=(",", ":")),
        )
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO earnings_surprise_observations (
                observation_key, symbol, reporting_period, fiscal_year,
                fiscal_quarter, actual_eps, consensus_eps, eps_basis, reported_at,
                publicly_available_at, retrieved_at, provider, source_endpoint,
                payload_id, point_in_time_supported, quality, quality_issues
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                observation_key,
                *values[:12],
                payload_id,
                *values[12:],
            ),
        )
        row = connection.execute(
            """
            SELECT symbol, reporting_period, fiscal_year, fiscal_quarter,
                   actual_eps, consensus_eps, eps_basis, reported_at,
                   publicly_available_at, retrieved_at, provider, source_endpoint,
                   point_in_time_supported, quality, quality_issues
            FROM earnings_surprise_observations WHERE observation_key = ?
            """,
            (observation_key,),
        ).fetchone()
        if row is None or tuple(row) != values:
            raise FundamentalStorageError(
                "Conflicting earnings-surprise observation for an existing key."
            )
        return cursor.rowcount == 1

    @staticmethod
    def _insert_payload(
        connection: sqlite3.Connection,
        payload: FundamentalPayload,
    ) -> tuple[int, bool]:
        insert_cursor = connection.execute(
            """
            INSERT OR IGNORE INTO fundamental_payloads (
                cik, provider, endpoint, request_url, retrieved_at,
                payload_hash, payload_json
            ) VALUES (?, 'sec_edgar', ?, ?, ?, ?, ?)
            """,
            (
                payload.cik,
                payload.endpoint,
                payload.request_url,
                _utc_isoformat(payload.retrieved_at),
                payload.payload_hash,
                payload.payload_json,
            ),
        )
        row = connection.execute(
            """
            SELECT id, cik, payload_json
            FROM fundamental_payloads
            WHERE provider = 'sec_edgar' AND endpoint = ? AND payload_hash = ?
            """,
            (payload.endpoint, payload.payload_hash),
        ).fetchone()
        if row is None or row["cik"] != payload.cik or row["payload_json"] != payload.payload_json:
            raise FundamentalStorageError("Conflicting SEC payload for an existing payload hash.")
        return row["id"], insert_cursor.rowcount == 1

    @staticmethod
    def _insert_filing(
        connection: sqlite3.Connection,
        filing: FundamentalFiling,
        payload_id: int,
    ) -> bool:
        values = (
            filing.cik,
            filing.accession_number,
            filing.form,
            filing.filing_date.isoformat(),
            _optional_utc_isoformat(filing.accepted_at),
            _utc_isoformat(filing.available_at),
            filing.availability_method,
            filing.period_of_report.isoformat() if filing.period_of_report else None,
            filing.primary_document,
            int(filing.is_amendment),
        )
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO fundamental_filings (
                cik, accession_number, form, filing_date, accepted_at,
                available_at, availability_method, period_of_report,
                primary_document, is_amendment, retrieved_at, source_payload_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (*values, _utc_isoformat(filing.retrieved_at), payload_id),
        )
        row = connection.execute(
            """
            SELECT form, filing_date, accepted_at, available_at, availability_method,
                   period_of_report, primary_document, is_amendment
            FROM fundamental_filings WHERE cik = ? AND accession_number = ?
            """,
            (filing.cik, filing.accession_number),
        ).fetchone()
        if row is None or tuple(row) != values[2:]:
            labels = ("form", "filing_date", "accepted_at", "available_at", "availability_method",
                "period_of_report", "primary_document", "is_amendment")
            mismatched = tuple(label for label, stored, observed in zip(labels, row, values[2:])
                if stored != observed)
            raise FundamentalStorageError(
                f"Conflicting filing metadata for {filing.accession_number} "
                f"({', '.join(mismatched)}); no records were changed."
            )
        return cursor.rowcount == 1

    @staticmethod
    def _insert_observation(
        connection: sqlite3.Connection,
        observation: FundamentalObservation,
        payload_id: int,
    ) -> bool:
        context_values = (
            observation.cik,
            observation.accession_number,
            observation.metric,
            observation.taxonomy,
            observation.tag,
            observation.period_start.isoformat() if observation.period_start else None,
            observation.period_end.isoformat(),
            observation.fiscal_year,
            observation.fiscal_period,
            observation.form,
            observation.filing_date.isoformat(),
            _optional_utc_isoformat(observation.accepted_at),
            observation.accounting_basis,
            observation.eps_basis,
            observation.frame,
        )
        prior_values = connection.execute(
            """
            SELECT value
            FROM fundamental_observations
            WHERE cik = ? AND accession_number = ? AND metric = ? AND taxonomy = ?
              AND tag = ? AND period_start IS ? AND period_end = ?
              AND fiscal_year IS ? AND fiscal_period IS ? AND form = ?
              AND filing_date = ? AND accepted_at IS ? AND accounting_basis = ?
              AND eps_basis IS ? AND frame IS ?
            """,
            context_values,
        ).fetchall()
        if any(Decimal(row["value"]) != observation.value for row in prior_values):
            raise FundamentalStorageError(
                "Conflicting values for the same SEC accession fact context; "
                "no records were changed."
            )

        identity = _observation_identity(observation)
        observation_key = sha256(
            json.dumps(identity, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        ).hexdigest()
        values = (
            observation.cik,
            observation.accession_number,
            observation.metric,
            observation.taxonomy,
            observation.tag,
            str(observation.value),
            observation.unit,
            observation.period_start.isoformat() if observation.period_start else None,
            observation.period_end.isoformat(),
            observation.fiscal_year,
            observation.fiscal_period,
            observation.form,
            observation.filing_date.isoformat(),
            _optional_utc_isoformat(observation.accepted_at),
            _utc_isoformat(observation.available_at),
            observation.availability_method,
            _utc_isoformat(observation.retrieved_at),
            observation.accounting_basis,
            observation.eps_basis,
            observation.quality.value,
            json.dumps(observation.quality_issues, separators=(",", ":")),
            observation.frame,
        )
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO fundamental_observations (
                observation_key, cik, accession_number, metric, taxonomy, tag,
                value, unit, period_start, period_end, fiscal_year, fiscal_period,
                form, filing_date, accepted_at, available_at, availability_method,
                retrieved_at, source_payload_id, accounting_basis, eps_basis,
                quality, quality_issues, frame
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                observation_key,
                *values[:17],
                payload_id,
                *values[17:],
            ),
        )
        row = connection.execute(
            """
            SELECT cik, accession_number, metric, taxonomy, tag, value, unit,
                   period_start, period_end, fiscal_year, fiscal_period, form,
                   filing_date, accepted_at, available_at, availability_method,
                   accounting_basis, eps_basis, quality, quality_issues, frame
            FROM fundamental_observations WHERE observation_key = ?
            """,
            (observation_key,),
        ).fetchone()
        expected = (*values[:16], *values[17:])
        if row is None or tuple(row) != expected:
            raise FundamentalStorageError(
                "Conflicting observation for an existing SEC fact; no records were changed."
            )
        return cursor.rowcount == 1

    @staticmethod
    def _insert_issue(
        connection: sqlite3.Connection,
        cik: str,
        issue: FundamentalDataIssue,
        payload_id: int | None,
    ) -> bool:
        identity = (
            cik,
            issue.code,
            issue.message,
            issue.accession_number,
            issue.taxonomy,
            issue.tag,
            issue.source_payload_hash,
        )
        issue_key = sha256(
            json.dumps(identity, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        ).hexdigest()
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO fundamental_data_issues (
                issue_key, cik, code, message, accession_number, taxonomy, tag,
                source_payload_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                issue_key,
                cik,
                issue.code,
                issue.message,
                issue.accession_number,
                issue.taxonomy,
                issue.tag,
                payload_id,
                _utc_isoformat(datetime.now(UTC)),
            ),
        )
        return cursor.rowcount == 1


_FUNDAMENTAL_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS fundamental_payloads (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cik TEXT NOT NULL,
        provider TEXT NOT NULL,
        endpoint TEXT NOT NULL,
        request_url TEXT NOT NULL,
        retrieved_at TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        UNIQUE (cik, provider, endpoint, payload_hash)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fundamental_filings (
        cik TEXT NOT NULL,
        accession_number TEXT NOT NULL,
        form TEXT NOT NULL,
        filing_date TEXT NOT NULL,
        accepted_at TEXT,
        available_at TEXT NOT NULL,
        availability_method TEXT NOT NULL,
        period_of_report TEXT,
        primary_document TEXT,
        is_amendment INTEGER NOT NULL CHECK (is_amendment IN (0, 1)),
        retrieved_at TEXT NOT NULL,
        source_payload_id INTEGER NOT NULL REFERENCES fundamental_payloads(id),
        PRIMARY KEY (cik, accession_number)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_fundamental_filings_point_in_time
    ON fundamental_filings(cik, available_at, accession_number)
    """,
    """
    CREATE TABLE IF NOT EXISTS fundamental_observations (
        observation_key TEXT PRIMARY KEY,
        cik TEXT NOT NULL,
        accession_number TEXT NOT NULL,
        metric TEXT NOT NULL,
        taxonomy TEXT NOT NULL,
        tag TEXT NOT NULL,
        value TEXT NOT NULL,
        unit TEXT NOT NULL,
        period_start TEXT,
        period_end TEXT NOT NULL,
        fiscal_year INTEGER,
        fiscal_period TEXT,
        form TEXT NOT NULL,
        filing_date TEXT NOT NULL,
        accepted_at TEXT,
        available_at TEXT NOT NULL,
        availability_method TEXT NOT NULL,
        retrieved_at TEXT NOT NULL,
        source_payload_id INTEGER NOT NULL REFERENCES fundamental_payloads(id),
        accounting_basis TEXT NOT NULL,
        eps_basis TEXT,
        quality TEXT NOT NULL CHECK (quality IN ('valid', 'indeterminate')),
        quality_issues TEXT NOT NULL,
        frame TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_fundamental_observations_point_in_time
    ON fundamental_observations(cik, available_at, metric, period_end)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_fundamental_observations_accession
    ON fundamental_observations(cik, accession_number, taxonomy, tag)
    """,
    """
    CREATE TABLE IF NOT EXISTS fundamental_data_issues (
        issue_key TEXT PRIMARY KEY,
        cik TEXT NOT NULL,
        code TEXT NOT NULL,
        message TEXT NOT NULL,
        accession_number TEXT,
        taxonomy TEXT,
        tag TEXT,
        source_payload_id INTEGER REFERENCES fundamental_payloads(id),
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS earnings_surprise_payloads (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol TEXT NOT NULL,
        provider TEXT NOT NULL,
        endpoint TEXT NOT NULL,
        request_url TEXT NOT NULL,
        retrieved_at TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        complete INTEGER NOT NULL CHECK (complete IN (0, 1)),
        UNIQUE (symbol, provider, endpoint, payload_hash)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS earnings_surprise_observations (
        observation_key TEXT PRIMARY KEY,
        symbol TEXT NOT NULL,
        reporting_period TEXT NOT NULL,
        fiscal_year INTEGER,
        fiscal_quarter INTEGER,
        actual_eps TEXT,
        consensus_eps TEXT,
        eps_basis TEXT NOT NULL,
        reported_at TEXT,
        publicly_available_at TEXT,
        retrieved_at TEXT NOT NULL,
        provider TEXT NOT NULL,
        source_endpoint TEXT NOT NULL,
        payload_id INTEGER NOT NULL REFERENCES earnings_surprise_payloads(id),
        point_in_time_supported INTEGER NOT NULL CHECK (point_in_time_supported IN (0, 1)),
        quality TEXT NOT NULL CHECK (quality IN ('valid', 'indeterminate')),
        quality_issues TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_earnings_surprises_as_of
    ON earnings_surprise_observations(symbol, retrieved_at, reporting_period)
    """,
    """
    CREATE TABLE IF NOT EXISTS earnings_surprise_issues (
        issue_key TEXT PRIMARY KEY,
        symbol TEXT NOT NULL,
        provider TEXT NOT NULL,
        code TEXT NOT NULL,
        message TEXT NOT NULL,
        payload_id INTEGER NOT NULL REFERENCES earnings_surprise_payloads(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fundamental_screen_results (
        result_key TEXT PRIMARY KEY,
        cik TEXT NOT NULL,
        symbol TEXT NOT NULL,
        as_of TEXT NOT NULL,
        evaluated_at TEXT NOT NULL,
        qualifies INTEGER NOT NULL CHECK (qualifies IN (0, 1)),
        criterion_count INTEGER NOT NULL CHECK (criterion_count > 0)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_fundamental_screen_as_of
    ON fundamental_screen_results(cik, as_of, evaluated_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS fundamental_calculation_results (
        calculation_key TEXT PRIMARY KEY,
        result_key TEXT NOT NULL REFERENCES fundamental_screen_results(result_key),
        ordinal INTEGER NOT NULL,
        name TEXT NOT NULL,
        criterion_json TEXT NOT NULL,
        UNIQUE (result_key, name),
        UNIQUE (result_key, ordinal)
    )
    """,
)


def _normalize_cik(cik: str) -> str:
    value = cik.strip()
    if not value.isdigit() or not 1 <= len(value) <= 10:
        raise ValueError("cik must contain between 1 and 10 digits")
    return value.zfill(10)


def _require_aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value


def _utc_isoformat(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _optional_utc_isoformat(value: datetime | None) -> str | None:
    return _utc_isoformat(value) if value is not None else None


def _parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise FundamentalStorageError("Stored SEC timestamp is not timezone-aware.")
    return parsed.astimezone(UTC)


def _row_to_filing(row: sqlite3.Row) -> FundamentalFiling:
    from datetime import date

    return FundamentalFiling(
        cik=row["cik"],
        accession_number=row["accession_number"],
        form=row["form"],
        filing_date=date.fromisoformat(row["filing_date"]),
        accepted_at=_parse_utc(row["accepted_at"]) if row["accepted_at"] else None,
        available_at=_parse_utc(row["available_at"]),
        availability_method=row["availability_method"],
        period_of_report=(
            date.fromisoformat(row["period_of_report"])
            if row["period_of_report"]
            else None
        ),
        primary_document=row["primary_document"],
        is_amendment=bool(row["is_amendment"]),
        retrieved_at=_parse_utc(row["retrieved_at"]),
        source_payload_hash=row["payload_hash"],
    )


def _row_to_observation(row: sqlite3.Row) -> FundamentalObservation:
    from datetime import date
    from decimal import Decimal

    return FundamentalObservation(
        cik=row["cik"],
        accession_number=row["accession_number"],
        metric=row["metric"],
        taxonomy=row["taxonomy"],
        tag=row["tag"],
        value=Decimal(row["value"]),
        unit=row["unit"],
        period_start=date.fromisoformat(row["period_start"]) if row["period_start"] else None,
        period_end=date.fromisoformat(row["period_end"]),
        fiscal_year=row["fiscal_year"],
        fiscal_period=row["fiscal_period"],
        form=row["form"],
        filing_date=date.fromisoformat(row["filing_date"]),
        accepted_at=_parse_utc(row["accepted_at"]) if row["accepted_at"] else None,
        available_at=_parse_utc(row["available_at"]),
        availability_method=row["availability_method"],
        retrieved_at=_parse_utc(row["retrieved_at"]),
        source_payload_hash=row["payload_hash"],
        accounting_basis=row["accounting_basis"],
        eps_basis=row["eps_basis"],
        quality=FundamentalQuality(row["quality"]),
        quality_issues=tuple(json.loads(row["quality_issues"])),
        frame=row["frame"],
    )


def _observation_identity(observation: FundamentalObservation) -> tuple[object, ...]:
    return (
        observation.cik,
        observation.accession_number,
        observation.metric,
        observation.taxonomy,
        observation.tag,
        str(observation.value),
        observation.unit,
        observation.period_start.isoformat() if observation.period_start else None,
        observation.period_end.isoformat(),
        observation.fiscal_year,
        observation.fiscal_period,
        observation.form,
        observation.filing_date.isoformat(),
        _optional_utc_isoformat(observation.accepted_at),
        _utc_isoformat(observation.available_at),
        observation.availability_method,
        observation.accounting_basis,
        observation.eps_basis,
        observation.quality.value,
        observation.quality_issues,
        observation.frame,
    )


def _stable_hash(value: object) -> str:
    return sha256(
        json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()


def _earnings_observation_identity(
    observation: EarningsSurpriseObservation,
) -> tuple[object, ...]:
    return (
        observation.symbol.upper(),
        observation.reporting_period.isoformat(),
        observation.fiscal_year,
        observation.fiscal_quarter,
        str(observation.actual_eps) if observation.actual_eps is not None else None,
        str(observation.consensus_eps)
        if observation.consensus_eps is not None
        else None,
        observation.eps_basis.value,
        _optional_utc_isoformat(observation.reported_at),
        _optional_utc_isoformat(observation.publicly_available_at),
        _utc_isoformat(observation.retrieved_at),
        observation.provider,
        observation.source_endpoint,
        observation.source_payload_hash,
        observation.point_in_time_supported,
        observation.quality.value,
        observation.quality_issues,
    )


def _screen_result_key(result: FundamentalScreenResult) -> str:
    criteria = tuple(_criterion_json(item) for item in result.criteria)
    return _stable_hash(
        (
            _normalize_cik(result.cik),
            result.symbol.upper(),
            _utc_isoformat(result.as_of),
            _utc_isoformat(result.evaluated_at),
            criteria,
        )
    )


def _criterion_json(criterion: FundamentalCriterionResult) -> str:
    data = {
        "name": criterion.name,
        "status": criterion.status.value,
        "value": str(criterion.value) if criterion.value is not None else None,
        "threshold": str(criterion.threshold) if criterion.threshold is not None else None,
        "source_references": [
            {
                "provider": source.provider,
                "source_id": source.source_id,
                "metric": source.metric,
                "tag": source.tag,
                "value": str(source.value) if source.value is not None else None,
                "unit": source.unit,
                "period_start": (
                    source.period_start.isoformat() if source.period_start else None
                ),
                "period_end": source.period_end.isoformat(),
                "available_at": (
                    _utc_isoformat(source.available_at)
                    if source.available_at is not None
                    else None
                ),
            }
            for source in criterion.source_references
        ],
        "calculation_method": criterion.calculation_method,
        "explanation": criterion.explanation,
    }
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _criterion_from_json(value: str) -> FundamentalCriterionResult:
    from datetime import date
    from decimal import Decimal

    data = json.loads(value)
    references = tuple(
        SourceReference(
            provider=source["provider"],
            source_id=source["source_id"],
            metric=source["metric"],
            tag=source["tag"],
            value=Decimal(source["value"]) if source["value"] is not None else None,
            unit=source["unit"],
            period_start=(
                date.fromisoformat(source["period_start"])
                if source["period_start"]
                else None
            ),
            period_end=date.fromisoformat(source["period_end"]),
            available_at=(
                _parse_utc(source["available_at"])
                if source["available_at"]
                else None
            ),
        )
        for source in data["source_references"]
    )
    return FundamentalCriterionResult(
        name=data["name"],
        status=CriterionStatus(data["status"]),
        value=Decimal(data["value"]) if data["value"] is not None else None,
        threshold=(
            Decimal(data["threshold"]) if data["threshold"] is not None else None
        ),
        source_references=references,
        calculation_method=data["calculation_method"],
        explanation=data["explanation"],
    )


def _load_screen_result(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
) -> FundamentalScreenResult:
    calculations = connection.execute(
        """
        SELECT ordinal, criterion_json
        FROM fundamental_calculation_results
        WHERE result_key = ?
        ORDER BY ordinal ASC
        """,
        (row["result_key"],),
    ).fetchall()
    if len(calculations) != row["criterion_count"]:
        raise FundamentalStorageError(
            "Persisted screen result has incomplete criterion calculations."
        )
    result = FundamentalScreenResult(
        cik=row["cik"],
        symbol=row["symbol"],
        as_of=_parse_utc(row["as_of"]),
        evaluated_at=_parse_utc(row["evaluated_at"]),
        criteria=tuple(_criterion_from_json(item["criterion_json"]) for item in calculations),
    )
    if result.qualifies != bool(row["qualifies"]):
        raise FundamentalStorageError(
            "Persisted screen qualification does not match its criterion results."
        )
    return result


def _row_to_earnings_observation(
    row: sqlite3.Row,
) -> EarningsSurpriseObservation:
    from datetime import date
    from decimal import Decimal

    return EarningsSurpriseObservation(
        symbol=row["symbol"],
        reporting_period=date.fromisoformat(row["reporting_period"]),
        fiscal_year=row["fiscal_year"],
        fiscal_quarter=row["fiscal_quarter"],
        actual_eps=Decimal(row["actual_eps"]) if row["actual_eps"] is not None else None,
        consensus_eps=(
            Decimal(row["consensus_eps"])
            if row["consensus_eps"] is not None
            else None
        ),
        eps_basis=EPSBasis(row["eps_basis"]),
        reported_at=_parse_utc(row["reported_at"]) if row["reported_at"] else None,
        publicly_available_at=(
            _parse_utc(row["publicly_available_at"])
            if row["publicly_available_at"]
            else None
        ),
        retrieved_at=_parse_utc(row["retrieved_at"]),
        provider=row["provider"],
        source_endpoint=row["source_endpoint"],
        source_payload_hash=row["payload_hash"],
        point_in_time_supported=bool(row["point_in_time_supported"]),
        quality=FundamentalQuality(row["quality"]),
        quality_issues=tuple(json.loads(row["quality_issues"])),
    )
