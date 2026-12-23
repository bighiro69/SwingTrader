from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
import errno
from functools import lru_cache
import hashlib
import json
import logging
import re
import socket
import ssl
import threading
import time as time_module
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import certifi
import exchange_calendars as xcals

from swing_trader.config import Settings, get_settings
from swing_trader.fundamentals.models import (
    FundamentalDataIssue,
    FundamentalFiling,
    FundamentalObservation,
    FundamentalPayload,
    FundamentalQuality,
    SECCompanyData,
)


logger = logging.getLogger(__name__)
UTC = timezone.utc
SEC_DATA_BASE_URL = "https://data.sec.gov"
SEC_ARCHIVE_NAME_PATTERN = re.compile(r"^CIK(\d+)-submissions-\d+\.json$")
SUPPORTED_FACTS = {
    "EarningsPerShareDiluted": ("eps", "diluted", frozenset({"USD / shares", "USD/shares"})),
    "EarningsPerShareBasic": ("eps", "basic", frozenset({"USD / shares", "USD/shares"})),
    "RevenueFromContractWithCustomerExcludingAssessedTax": (
        "revenue",
        None,
        frozenset({"USD"}),
    ),
    "Revenues": ("revenue", None, frozenset({"USD"})),
    "SalesRevenueNet": ("revenue", None, frozenset({"USD"})),
    "NetIncomeLoss": ("net_income", None, frozenset({"USD"})),
    "StockholdersEquity": ("stockholders_equity", None, frozenset({"USD"})),
}
REQUIRED_FACT_GROUPS = {
    "eps_diluted": ("EarningsPerShareDiluted",),
    "revenue": (
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
    ),
    "net_income": ("NetIncomeLoss",),
    "stockholders_equity": ("StockholdersEquity",),
}


class SECProviderError(RuntimeError):
    """Base error for SEC EDGAR integration failures."""


class SECConfigurationError(SECProviderError):
    """SEC EDGAR configuration is invalid."""


class SECAPIError(SECProviderError):
    """SEC EDGAR returned an HTTP error."""


class SECConnectionError(SECProviderError):
    """SEC EDGAR could not be reached."""


class SECResponseError(SECProviderError):
    """SEC EDGAR returned malformed or incomplete data."""


class JSONTransport(Protocol):
    def get(self, url: str, headers: Mapping[str, str], timeout: float) -> bytes: ...


class _UrllibJSONTransport:
    def __init__(self) -> None:
        self._ssl_context = ssl.create_default_context(cafile=certifi.where())

    def get(self, url: str, headers: Mapping[str, str], timeout: float) -> bytes:
        request = Request(url, headers=dict(headers), method="GET")
        try:
            with urlopen(request, timeout=timeout, context=self._ssl_context) as response:
                return response.read()
        except HTTPError as exc:
            logger.warning("SEC EDGAR request failed with HTTP %s", exc.code)
            raise SECAPIError(
                f"SEC EDGAR returned HTTP {exc.code} for the requested endpoint."
            ) from exc
        except URLError as exc:
            detail = _connection_failure_detail(exc.reason)
            logger.error("SEC EDGAR transport connection failed: %s", detail)
            raise SECConnectionError(
                f"Could not connect to SEC EDGAR: {detail}."
            ) from exc
        except TimeoutError as exc:
            detail = _connection_failure_detail(exc)
            logger.error("SEC EDGAR transport connection failed: %s", detail)
            raise SECConnectionError(
                f"Could not connect to SEC EDGAR: {detail}."
            ) from exc


class SECEDGARClient:
    """Read-only client for SEC submissions and standard Company Facts data."""

    def __init__(
        self,
        settings: Settings | None = None,
        transport: JSONTransport | None = None,
        *,
        timeout: float = 20.0,
        min_request_interval: float = 0.11,
    ) -> None:
        self.settings = settings or get_settings()
        self.user_agent = self.settings.sec_user_agent
        if not self.user_agent:
            raise SECConfigurationError(
                "SEC_USER_AGENT is required and must identify the application and a contact."
            )
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        if min_request_interval < 0:
            raise ValueError("min_request_interval must not be negative")
        self._transport = transport or _UrllibJSONTransport()
        self._timeout = timeout
        self._min_request_interval = min_request_interval
        self._request_lock = threading.Lock()
        self._last_request_started = 0.0

    def get_company_data(self, cik: str | int) -> SECCompanyData:
        """Fetch all SEC submission shards and standard US-GAAP company facts."""
        normalized_cik = _normalize_cik(cik)
        payloads: list[FundamentalPayload] = []
        issues: list[FundamentalDataIssue] = []
        filing_map: dict[str, FundamentalFiling] = {}
        complete = True

        submissions_url = f"{SEC_DATA_BASE_URL}/submissions/CIK{normalized_cik}.json"
        submissions, payload = self._get_json(
            normalized_cik, "submissions", submissions_url
        )
        payloads.append(payload)
        company_name = _required_string(submissions, "name", "submissions")
        self._validate_response_cik(submissions, normalized_cik, "submissions")

        filings_section = submissions.get("filings")
        if not isinstance(filings_section, Mapping):
            raise SECResponseError("SEC submissions response is missing filings metadata.")
        recent = filings_section.get("recent")
        if not isinstance(recent, Mapping):
            raise SECResponseError("SEC submissions response is missing recent filing arrays.")
        complete = self._parse_submission_rows(
            normalized_cik, recent, payload, payload.retrieved_at, filing_map, issues
        )

        if "files" not in filings_section:
            issues.append(
                FundamentalDataIssue(
                    code="missing_archive_metadata",
                    message=(
                        "SEC submissions response is missing archive metadata; "
                        "historical filing coverage may be incomplete."
                    ),
                    source_payload_hash=payload.payload_hash,
                )
            )
            archive_files: object = []
            complete = False
        else:
            archive_files = filings_section["files"]
        if not isinstance(archive_files, list):
            raise SECResponseError("SEC submissions archive list is malformed.")
        for archive in archive_files:
            if not isinstance(archive, Mapping):
                raise SECResponseError("SEC submissions archive entry is malformed.")
            name = archive.get("name")
            archive_name_match = (
                SEC_ARCHIVE_NAME_PATTERN.fullmatch(name) if isinstance(name, str) else None
            )
            if archive_name_match is None:
                raise SECResponseError("SEC submissions archive filename is invalid.")
            try:
                archive_cik = _normalize_cik(archive_name_match.group(1))
            except ValueError as exc:
                raise SECResponseError(
                    "SEC submissions archive filename contains an invalid CIK."
                ) from exc
            if archive_cik != normalized_cik:
                raise SECResponseError(
                    "SEC submissions archive filename CIK does not match the request."
                )
            archive_url = f"{SEC_DATA_BASE_URL}/submissions/{name}"
            archive_data, archive_payload = self._get_json(
                normalized_cik, "submissions_archive", archive_url
            )
            payloads.append(archive_payload)
            self._validate_response_cik(
                archive_data,
                normalized_cik,
                "submissions archive",
                required=False,
            )
            rows = archive_data.get("filings")
            if isinstance(rows, Mapping):
                rows = rows.get("recent")
            if not isinstance(rows, Mapping):
                rows = archive_data
            archive_complete = self._parse_submission_rows(
                normalized_cik,
                rows,
                archive_payload,
                archive_payload.retrieved_at,
                filing_map,
                issues,
            )
            complete = complete and archive_complete

        facts_url = f"{SEC_DATA_BASE_URL}/api/xbrl/companyfacts/CIK{normalized_cik}.json"
        company_facts, facts_payload = self._get_json(
            normalized_cik, "companyfacts", facts_url
        )
        payloads.append(facts_payload)
        self._validate_response_cik(company_facts, normalized_cik, "company facts")
        facts = company_facts.get("facts")
        if not isinstance(facts, Mapping):
            raise SECResponseError("SEC company facts response is missing the facts object.")
        us_gaap = facts.get("us-gaap")
        if not isinstance(us_gaap, Mapping):
            issues.append(
                FundamentalDataIssue(
                    code="us_gaap_unavailable",
                    message="The issuer has no standard US-GAAP Company Facts taxonomy.",
                    source_payload_hash=facts_payload.payload_hash,
                )
            )
            return SECCompanyData(
                cik=normalized_cik,
                company_name=company_name,
                filings=tuple(sorted(filing_map.values(), key=_filing_sort_key)),
                observations=(),
                payloads=tuple(payloads),
                issues=tuple(issues),
                complete=complete,
            )

        for taxonomy in facts:
            if taxonomy not in {"us-gaap", "dei"}:
                issues.append(
                    FundamentalDataIssue(
                        code="unsupported_accounting_taxonomy",
                        message=f"SEC taxonomy {taxonomy!r} is not normalized as US GAAP.",
                        source_payload_hash=facts_payload.payload_hash,
                    )
                )
        for metric, tags in REQUIRED_FACT_GROUPS.items():
            if not any(tag in us_gaap for tag in tags):
                issues.append(
                    FundamentalDataIssue(
                        code="missing_supported_fact",
                        message=f"No supported US-GAAP XBRL fact tag was returned for {metric}.",
                        source_payload_hash=facts_payload.payload_hash,
                    )
                )

        observations = self._parse_company_facts(
            normalized_cik,
            us_gaap,
            facts_payload,
            facts_payload.retrieved_at,
            filing_map,
            issues,
        )
        return SECCompanyData(
            cik=normalized_cik,
            company_name=company_name,
            filings=tuple(sorted(filing_map.values(), key=_filing_sort_key)),
            observations=tuple(observations),
            payloads=tuple(payloads),
            issues=tuple(issues),
            complete=complete,
        )

    def _get_json(
        self,
        cik: str,
        endpoint: str,
        url: str,
    ) -> tuple[Mapping[str, object], FundamentalPayload]:
        self._pace_requests()
        try:
            body = self._transport.get(
                url,
                {"User-Agent": self.user_agent, "Accept": "application/json"},
                self._timeout,
            )
        except SECConnectionError as exc:
            detail = _connection_failure_detail(exc.__cause__ or exc)
            logger.error(
                "SEC EDGAR connection failed for endpoint %s: %s",
                endpoint,
                detail,
            )
            raise SECConnectionError(
                f"SEC EDGAR connection failed for endpoint {endpoint}: {detail}."
            ) from exc
        except SECProviderError:
            raise
        except OSError as exc:
            detail = _connection_failure_detail(exc)
            logger.error(
                "SEC EDGAR transport failed for endpoint %s: %s",
                endpoint,
                detail,
            )
            raise SECConnectionError(
                f"SEC EDGAR transport failed for endpoint {endpoint}: {detail}."
            ) from exc

        retrieved_at = datetime.now(UTC)
        try:
            text = body.decode("utf-8")
            response = json.loads(text, parse_float=Decimal)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SECResponseError(
                f"SEC EDGAR returned invalid JSON for endpoint {endpoint}."
            ) from exc
        if not isinstance(response, Mapping):
            raise SECResponseError(
                f"SEC EDGAR returned an unexpected response for endpoint {endpoint}."
            )
        payload_hash = hashlib.sha256(body).hexdigest()
        return response, FundamentalPayload(
            cik=cik,
            endpoint=endpoint,
            request_url=url,
            retrieved_at=retrieved_at,
            payload_hash=payload_hash,
            payload_json=text,
        )

    def _pace_requests(self) -> None:
        with self._request_lock:
            elapsed = time_module.monotonic() - self._last_request_started
            delay = self._min_request_interval - elapsed
            if delay > 0:
                time_module.sleep(delay)
            self._last_request_started = time_module.monotonic()

    @staticmethod
    def _validate_response_cik(
        response: Mapping[str, object],
        expected_cik: str,
        description: str,
        *,
        required: bool = True,
    ) -> None:
        value = response.get("cik")
        if value is None and not required:
            return
        try:
            response_cik = _normalize_cik(value)
        except (TypeError, ValueError) as exc:
            raise SECResponseError(f"SEC {description} response has an invalid CIK.") from exc
        if response_cik != expected_cik:
            raise SECResponseError(f"SEC {description} response CIK does not match the request.")

    def _parse_submission_rows(
        self,
        cik: str,
        rows: Mapping[str, object],
        payload: FundamentalPayload,
        retrieved_at: datetime,
        output: dict[str, FundamentalFiling],
        issues: list[FundamentalDataIssue],
    ) -> bool:
        required_names = ("accessionNumber", "form", "filingDate")
        arrays: dict[str, Sequence[object]] = {}
        for name in required_names:
            value = rows.get(name)
            if not isinstance(value, list):
                raise SECResponseError(f"SEC filing data is missing the {name} array.")
            arrays[name] = value
        row_count = len(arrays["accessionNumber"])
        if any(len(values) != row_count for values in arrays.values()):
            raise SECResponseError("SEC filing arrays have inconsistent lengths.")

        optional_names = ("acceptanceDateTime", "reportDate", "primaryDocument")
        optional: dict[str, Sequence[object]] = {}
        for name in optional_names:
            if name not in rows:
                optional[name] = ()
                continue
            value = rows[name]
            if not isinstance(value, list):
                issues.append(
                    FundamentalDataIssue(
                        code="optional_filing_array_malformed",
                        message=f"Optional SEC filing array {name} is malformed.",
                        source_payload_hash=payload.payload_hash,
                    )
                )
                optional[name] = ()
            elif len(value) != row_count:
                issues.append(
                    FundamentalDataIssue(
                        code="optional_filing_array_incomplete",
                        message=f"Optional SEC filing array {name} has inconsistent length.",
                        source_payload_hash=payload.payload_hash,
                    )
                )
                optional[name] = ()
            else:
                optional[name] = value

        complete = True
        for index in range(row_count):
            try:
                accession = _required_row_string(arrays["accessionNumber"][index])
                form = _required_row_string(arrays["form"][index])
                filed_at = date.fromisoformat(
                    _required_row_string(arrays["filingDate"][index])
                )
            except (TypeError, ValueError) as exc:
                issues.append(
                    FundamentalDataIssue(
                        code="invalid_filing_record",
                        message="A SEC filing row has an invalid accession, form, or filing date.",
                        source_payload_hash=payload.payload_hash,
                    )
                )
                complete = False
                continue

            accepted_raw = _optional_array_value(optional["acceptanceDateTime"], index)
            accepted_at = _parse_accepted_at(accepted_raw)
            if accepted_raw and accepted_at is None:
                issues.append(
                    FundamentalDataIssue(
                        code="invalid_acceptance_timestamp",
                        message="Filing acceptance timestamp is invalid; next-session availability is used.",
                        accession_number=accession,
                        source_payload_hash=payload.payload_hash,
                    )
                )
            availability_method = "accepted_at" if accepted_at else "next_session_fallback"
            available_at = accepted_at or _next_session_open(filed_at)
            report_raw = _optional_array_value(optional["reportDate"], index)
            period_of_report = _parse_optional_date(report_raw)
            if report_raw and period_of_report is None:
                issues.append(
                    FundamentalDataIssue(
                        code="invalid_period_of_report",
                        message="A filing has an invalid period-of-report date.",
                        accession_number=accession,
                        source_payload_hash=payload.payload_hash,
                    )
                )
            primary_document = _optional_string(
                _optional_array_value(optional["primaryDocument"], index)
            )
            filing = FundamentalFiling(
                cik=cik,
                accession_number=accession,
                form=form,
                filing_date=filed_at,
                accepted_at=accepted_at,
                available_at=available_at,
                availability_method=availability_method,
                period_of_report=period_of_report,
                primary_document=primary_document,
                is_amendment=form.upper().endswith("/A"),
                retrieved_at=retrieved_at,
                source_payload_hash=payload.payload_hash,
            )
            previous = output.get(accession)
            if previous is not None:
                # SEC submissions can repeat an accession in the recent window
                # and an archive shard. The retrieval payload/timestamp naturally
                # differs; compare the filing facts that define point-in-time
                # availability and retain the first source reference.
                comparable = lambda item: (
                    item.cik, item.accession_number, item.form, item.filing_date,
                    item.accepted_at, item.available_at, item.availability_method,
                    item.period_of_report, item.primary_document, item.is_amendment,
                )
                if comparable(previous) != comparable(filing):
                    raise SECResponseError(
                        "SEC submissions contain conflicting authoritative metadata "
                        "for one accession number."
                    )
                continue
            output[accession] = filing
        return complete

    def _parse_company_facts(
        self,
        cik: str,
        us_gaap: Mapping[str, object],
        payload: FundamentalPayload,
        retrieved_at: datetime,
        filings: Mapping[str, FundamentalFiling],
        issues: list[FundamentalDataIssue],
    ) -> list[FundamentalObservation]:
        observations: list[FundamentalObservation] = []
        for tag, (metric, eps_basis, expected_units) in SUPPORTED_FACTS.items():
            definition = us_gaap.get(tag)
            if definition is None:
                continue
            if not isinstance(definition, Mapping):
                issues.append(
                    FundamentalDataIssue(
                        code="malformed_fact_definition",
                        message=f"SEC fact definition for {tag} is malformed.",
                        taxonomy="us-gaap",
                        tag=tag,
                        source_payload_hash=payload.payload_hash,
                    )
                )
                continue
            units = definition.get("units")
            if not isinstance(units, Mapping):
                issues.append(
                    FundamentalDataIssue(
                        code="missing_fact_units",
                        message=f"SEC fact {tag} has no unit mapping.",
                        taxonomy="us-gaap",
                        tag=tag,
                        source_payload_hash=payload.payload_hash,
                    )
                )
                continue
            for unit, values in units.items():
                if unit not in expected_units:
                    issues.append(
                        FundamentalDataIssue(
                            code="unsupported_fact_unit",
                            message=f"SEC fact {tag} uses unsupported unit {unit!r}.",
                            taxonomy="us-gaap",
                            tag=tag,
                            source_payload_hash=payload.payload_hash,
                        )
                    )
                    continue
                if not isinstance(values, list):
                    issues.append(
                        FundamentalDataIssue(
                            code="malformed_fact_values",
                            message=f"SEC fact values for {tag} and {unit} are malformed.",
                            taxonomy="us-gaap",
                            tag=tag,
                            source_payload_hash=payload.payload_hash,
                        )
                    )
                    continue
                for raw_fact in values:
                    if not isinstance(raw_fact, Mapping):
                        issues.append(
                            FundamentalDataIssue(
                                code="malformed_fact_record",
                                message=f"SEC fact record for {tag} is malformed.",
                                taxonomy="us-gaap",
                                tag=tag,
                                source_payload_hash=payload.payload_hash,
                            )
                        )
                        continue
                    try:
                        observation = self._make_observation(
                            cik,
                            metric,
                            tag,
                            eps_basis,
                            unit,
                            raw_fact,
                            payload,
                            retrieved_at,
                            filings,
                        )
                    except (ValueError, TypeError, InvalidOperation) as exc:
                        issues.append(
                            FundamentalDataIssue(
                                code="invalid_financial_observation",
                                message=f"SEC fact {tag} was not normalized: {exc}",
                                accession_number=_optional_string(raw_fact.get("accn")),
                                taxonomy="us-gaap",
                                tag=tag,
                                source_payload_hash=payload.payload_hash,
                            )
                        )
                        continue
                    if observation.quality is FundamentalQuality.INDETERMINATE:
                        if observation.accession_number not in filings:
                            issues.append(
                                FundamentalDataIssue(
                                    code="unmatched_filing_accession",
                                    message=(
                                        "SEC Company Facts accession was not found in "
                                        "company submissions; this observation is indeterminate."
                                    ),
                                    accession_number=observation.accession_number,
                                    taxonomy="us-gaap",
                                    tag=tag,
                                    source_payload_hash=payload.payload_hash,
                                )
                            )
                            # Keep the immutable Company Facts payload and its
                            # unmatched-accession issue. Do not create a
                            # normalized observation without a verified filing
                            # relation; the repository correctly rejects that.
                            continue
                        issues.append(
                            FundamentalDataIssue(
                                code="incompatible_financial_observation",
                                message="; ".join(observation.quality_issues),
                                accession_number=observation.accession_number,
                                taxonomy="us-gaap",
                                tag=tag,
                                source_payload_hash=payload.payload_hash,
                            )
                        )
                    observations.append(observation)
        return observations

    def _make_observation(
        self,
        cik: str,
        metric: str,
        tag: str,
        eps_basis: str | None,
        unit: str,
        raw_fact: Mapping[str, object],
        payload: FundamentalPayload,
        retrieved_at: datetime,
        filings: Mapping[str, FundamentalFiling],
    ) -> FundamentalObservation:
        accession = _required_string(raw_fact, "accn", f"SEC fact {tag}")
        form = _required_string(raw_fact, "form", f"SEC fact {tag}")
        filing_date = date.fromisoformat(
            _required_string(raw_fact, "filed", f"SEC fact {tag}")
        )
        period_end = date.fromisoformat(
            _required_string(raw_fact, "end", f"SEC fact {tag}")
        )
        period_start = _parse_optional_date(raw_fact.get("start"))
        start_raw = raw_fact.get("start")
        if start_raw is not None and period_start is None:
            raise ValueError("period start is invalid")
        value = Decimal(str(raw_fact.get("val")))
        if not value.is_finite():
            raise ValueError("value is not finite")
        filing = filings.get(accession)
        accepted_at = filing.accepted_at if filing is not None else None
        availability_method = "accepted_at" if accepted_at else "next_session_fallback"
        available_at = accepted_at or _next_session_open(filing_date)
        quality_issues: list[str] = []
        if filing is None:
            quality_issues.append(
                "Fact accession was not found in SEC submissions; filing availability cannot be verified."
            )
        if eps_basis == "basic":
            quality_issues.append(
                "Basic EPS is retained for provenance but is not comparable to GAAP diluted EPS."
            )
        if filing is not None and filing.form != form:
            quality_issues.append("Fact form does not match the filing metadata.")
        if filing is not None and filing.filing_date != filing_date:
            quality_issues.append("Fact filing date does not match the submission metadata.")
        quality = (
            FundamentalQuality.INDETERMINATE
            if quality_issues
            else FundamentalQuality.VALID
        )
        observation_issues = tuple(quality_issues)
        fiscal_year = _optional_integer(raw_fact.get("fy"))
        fiscal_period = _optional_string(raw_fact.get("fp"))
        return FundamentalObservation(
            cik=cik,
            accession_number=accession,
            metric=metric,
            taxonomy="us-gaap",
            tag=tag,
            value=value,
            unit=unit,
            period_start=period_start,
            period_end=period_end,
            fiscal_year=fiscal_year,
            fiscal_period=fiscal_period,
            # SEC submissions are the canonical filing-time source. Preserve any
            # Company Facts mismatch in quality_issues and in the raw payload,
            # but bind the normalized record to verified submission metadata.
            form=filing.form if filing is not None else form,
            filing_date=filing.filing_date if filing is not None else filing_date,
            accepted_at=accepted_at,
            available_at=available_at,
            availability_method=availability_method,
            retrieved_at=retrieved_at,
            source_payload_hash=payload.payload_hash,
            accounting_basis="us_gaap",
            eps_basis=eps_basis,
            quality=quality,
            quality_issues=observation_issues,
            frame=_optional_string(raw_fact.get("frame")),
        )


def _normalize_cik(cik: object) -> str:
    if isinstance(cik, bool) or not isinstance(cik, (str, int)):
        raise ValueError("cik must be a numeric SEC identifier")
    value = str(cik).strip()
    if not value.isdigit() or not 1 <= len(value) <= 10:
        raise ValueError("cik must contain between 1 and 10 digits")
    return value.zfill(10)


def _required_string(response: Mapping[str, object], key: str, description: str) -> str:
    return _required_row_string(response.get(key), f"{description} {key}")


def _required_row_string(value: object, description: str = "value") -> str:
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise ValueError(f"{description} is missing or invalid")
    text = str(value).strip()
    if not text:
        raise ValueError(f"{description} is empty")
    return text


def _optional_string(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _optional_integer(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _parse_optional_date(value: object) -> date | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _parse_accepted_at(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def _connection_failure_detail(reason: object) -> str:
    if isinstance(reason, URLError):
        reason = reason.reason
    if isinstance(reason, ssl.SSLCertVerificationError):
        return "TLS certificate verification failed"
    if isinstance(reason, ssl.SSLError):
        return "TLS handshake failed"
    if isinstance(reason, socket.gaierror):
        return "DNS resolution failed"
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return "connection timed out"
    if isinstance(reason, ConnectionRefusedError):
        return "connection refused"
    if isinstance(reason, OSError):
        if reason.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH):
            return "network route unavailable"
        return f"network error ({type(reason).__name__}, errno={reason.errno})"
    if isinstance(reason, str):
        normalized = reason.lower()
        if "certificate" in normalized or "issuer" in normalized:
            return "TLS certificate verification failed"
        if "name resolution" in normalized or "name or service not known" in normalized:
            return "DNS resolution failed"
        if "timed out" in normalized:
            return "connection timed out"
        if "proxy" in normalized or "tunnel" in normalized:
            return "proxy connection failed"
    return f"network error ({type(reason).__name__})"


def _optional_array_value(values: Sequence[object], index: int) -> object | None:
    return values[index] if index < len(values) else None


@lru_cache(maxsize=2048)
def _next_session_open(filed_at: date) -> datetime:
    first_date = filed_at + timedelta(days=1)
    last_date = first_date + timedelta(days=14)
    calendar = xcals.get_calendar("XNYS")
    sessions = calendar.sessions_in_range(first_date.isoformat(), last_date.isoformat())
    if len(sessions) == 0:
        raise SECResponseError("Could not find a future XNYS session for SEC availability.")
    return calendar.session_open(sessions[0]).to_pydatetime().astimezone(UTC)


def _filing_sort_key(filing: FundamentalFiling) -> tuple[datetime, str]:
    return filing.available_at, filing.accession_number
