from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import StrEnum
import hashlib
import re
from typing import Literal


_CIK_PATTERN = re.compile(r"^\d{10}$")
_REQUIRED_SCREEN_CRITERIA = frozenset(
    {
        "quarterly_eps_growth_yoy",
        "quarterly_revenue_growth_yoy",
        "annual_eps_growth",
        "roe",
        "eps_growth_acceleration",
        "two_consecutive_quarters_growth",
        "earnings_surprises",
    }
)


class FundamentalQuality(StrEnum):
    VALID = "valid"
    INDETERMINATE = "indeterminate"


class EPSBasis(StrEnum):
    GAAP_DILUTED = "gaap_diluted"
    NON_GAAP = "non_gaap"
    UNKNOWN = "unknown"


class CriterionStatus(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    INDETERMINATE = "INDETERMINATE"


@dataclass(frozen=True)
class FundamentalPayload:
    cik: str
    endpoint: str
    request_url: str
    retrieved_at: datetime
    payload_hash: str
    payload_json: str

    def __post_init__(self) -> None:
        if not _CIK_PATTERN.fullmatch(self.cik):
            raise ValueError("cik must be a zero-padded 10-digit identifier")
        if self.retrieved_at.tzinfo is None or self.retrieved_at.utcoffset() is None:
            raise ValueError("retrieved_at must be timezone-aware")
        if not self.payload_hash or not self.payload_json:
            raise ValueError("payload hash and JSON must not be empty")
        expected_hash = hashlib.sha256(self.payload_json.encode("utf-8")).hexdigest()
        if self.payload_hash != expected_hash:
            raise ValueError("payload_hash does not match payload_json")


@dataclass(frozen=True)
class FundamentalFiling:
    cik: str
    accession_number: str
    form: str
    filing_date: date
    accepted_at: datetime | None
    available_at: datetime
    availability_method: Literal["accepted_at", "next_session_fallback"]
    period_of_report: date | None
    primary_document: str | None
    is_amendment: bool
    retrieved_at: datetime
    source_payload_hash: str

    def __post_init__(self) -> None:
        if not _CIK_PATTERN.fullmatch(self.cik):
            raise ValueError("cik must be a zero-padded 10-digit identifier")
        if not self.accession_number or not self.form:
            raise ValueError("accession_number and form must not be empty")
        if self.availability_method not in ("accepted_at", "next_session_fallback"):
            raise ValueError("availability_method is unsupported")
        if (self.accepted_at is None) != (
            self.availability_method == "next_session_fallback"
        ):
            raise ValueError("availability_method does not match accepted_at")
        for name, value in (
            ("accepted_at", self.accepted_at),
            ("available_at", self.available_at),
            ("retrieved_at", self.retrieved_at),
        ):
            if value is not None and (value.tzinfo is None or value.utcoffset() is None):
                raise ValueError(f"{name} must be timezone-aware")
        if self.accepted_at is not None and (
            self.accepted_at.astimezone(timezone.utc)
            != self.available_at.astimezone(timezone.utc)
        ):
            raise ValueError("available_at must equal accepted_at when acceptance is known")


@dataclass(frozen=True)
class FundamentalObservation:
    cik: str
    accession_number: str
    metric: str
    taxonomy: str
    tag: str
    value: Decimal
    unit: str
    period_start: date | None
    period_end: date
    fiscal_year: int | None
    fiscal_period: str | None
    form: str
    filing_date: date
    accepted_at: datetime | None
    available_at: datetime
    availability_method: Literal["accepted_at", "next_session_fallback"]
    retrieved_at: datetime
    source_payload_hash: str
    accounting_basis: Literal["us_gaap", "unknown"]
    eps_basis: Literal["diluted", "basic"] | None
    quality: FundamentalQuality = FundamentalQuality.VALID
    quality_issues: tuple[str, ...] = ()
    frame: str | None = None

    def __post_init__(self) -> None:
        if not _CIK_PATTERN.fullmatch(self.cik):
            raise ValueError("cik must be a zero-padded 10-digit identifier")
        if not all((self.accession_number, self.metric, self.taxonomy, self.tag, self.unit)):
            raise ValueError("observation source identifiers and unit must not be empty")
        if self.period_start is not None and self.period_start > self.period_end:
            raise ValueError("period_start must not be later than period_end")
        if not self.value.is_finite():
            raise ValueError("observation value must be finite")
        if self.fiscal_year is not None and self.fiscal_year < 1:
            raise ValueError("fiscal_year must be positive")
        if self.availability_method not in ("accepted_at", "next_session_fallback"):
            raise ValueError("availability_method is unsupported")
        if (self.accepted_at is None) != (
            self.availability_method == "next_session_fallback"
        ):
            raise ValueError("availability_method does not match accepted_at")
        for name, value in (
            ("accepted_at", self.accepted_at),
            ("available_at", self.available_at),
            ("retrieved_at", self.retrieved_at),
        ):
            if value is not None and (value.tzinfo is None or value.utcoffset() is None):
                raise ValueError(f"{name} must be timezone-aware")
        if self.quality is FundamentalQuality.INDETERMINATE and not self.quality_issues:
            raise ValueError("indeterminate observations must include a reason")


@dataclass(frozen=True)
class FundamentalDataIssue:
    code: str
    message: str
    accession_number: str | None = None
    taxonomy: str | None = None
    tag: str | None = None
    source_payload_hash: str | None = None


@dataclass(frozen=True)
class SECCompanyData:
    cik: str
    company_name: str
    filings: tuple[FundamentalFiling, ...]
    observations: tuple[FundamentalObservation, ...]
    payloads: tuple[FundamentalPayload, ...]
    issues: tuple[FundamentalDataIssue, ...] = ()
    complete: bool = True


@dataclass(frozen=True)
class EarningsSurprisePayload:
    symbol: str
    endpoint: str
    request_url: str
    retrieved_at: datetime
    payload_hash: str
    payload_json: str

    def __post_init__(self) -> None:
        if not self.symbol.strip() or not self.endpoint:
            raise ValueError("symbol and endpoint must not be empty")
        if self.retrieved_at.tzinfo is None or self.retrieved_at.utcoffset() is None:
            raise ValueError("retrieved_at must be timezone-aware")
        if not self.payload_hash or not self.payload_json:
            raise ValueError("payload hash and JSON must not be empty")
        expected_hash = hashlib.sha256(self.payload_json.encode("utf-8")).hexdigest()
        if self.payload_hash != expected_hash:
            raise ValueError("payload_hash does not match payload_json")


@dataclass(frozen=True)
class EarningsSurpriseObservation:
    symbol: str
    reporting_period: date
    fiscal_year: int | None
    fiscal_quarter: int | None
    actual_eps: Decimal | None
    consensus_eps: Decimal | None
    eps_basis: EPSBasis
    reported_at: datetime | None
    publicly_available_at: datetime | None
    retrieved_at: datetime
    provider: str
    source_endpoint: str
    source_payload_hash: str
    point_in_time_supported: bool
    quality: FundamentalQuality
    quality_issues: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.symbol.strip() or not self.provider or not self.source_endpoint:
            raise ValueError("symbol, provider, and source endpoint must not be empty")
        if self.fiscal_year is not None and self.fiscal_year < 1:
            raise ValueError("fiscal_year must be positive")
        if self.fiscal_quarter is not None and self.fiscal_quarter not in range(1, 5):
            raise ValueError("fiscal_quarter must be between 1 and 4")
        for value in (self.actual_eps, self.consensus_eps):
            if value is not None and not value.is_finite():
                raise ValueError("earnings surprise EPS values must be finite")
        for name, value in (
            ("reported_at", self.reported_at),
            ("publicly_available_at", self.publicly_available_at),
            ("retrieved_at", self.retrieved_at),
        ):
            if value is not None and (value.tzinfo is None or value.utcoffset() is None):
                raise ValueError(f"{name} must be timezone-aware")
        if self.quality is FundamentalQuality.INDETERMINATE and not self.quality_issues:
            raise ValueError("indeterminate earnings records must include a reason")


@dataclass(frozen=True)
class EarningsSurpriseBatch:
    symbol: str
    observations: tuple[EarningsSurpriseObservation, ...]
    payload: EarningsSurprisePayload
    issues: tuple[FundamentalDataIssue, ...] = ()
    complete: bool = True
    provider: str = "finnhub"

    def __post_init__(self) -> None:
        if not self.symbol.strip() or not self.provider:
            raise ValueError("symbol and provider must not be empty")
        if self.payload.symbol.upper() != self.symbol.upper():
            raise ValueError("payload symbol does not match batch symbol")
        if any(item.symbol.upper() != self.symbol.upper() for item in self.observations):
            raise ValueError("observation symbol does not match batch symbol")


@dataclass(frozen=True)
class SourceReference:
    provider: str
    source_id: str
    metric: str
    tag: str | None
    value: Decimal | None
    unit: str | None
    period_start: date | None
    period_end: date
    available_at: datetime | None


@dataclass(frozen=True)
class FundamentalCriterionResult:
    name: str
    status: CriterionStatus
    value: Decimal | None
    threshold: Decimal | None
    source_references: tuple[SourceReference, ...]
    calculation_method: str
    explanation: str

    def __post_init__(self) -> None:
        if not self.name or not self.calculation_method or not self.explanation:
            raise ValueError("criterion name, method, and explanation are required")
        if self.value is not None and not self.value.is_finite():
            raise ValueError("criterion value must be finite")
        if self.threshold is not None and not self.threshold.is_finite():
            raise ValueError("criterion threshold must be finite")


@dataclass(frozen=True)
class FundamentalScreenResult:
    cik: str
    symbol: str
    as_of: datetime
    evaluated_at: datetime
    criteria: tuple[FundamentalCriterionResult, ...]

    def __post_init__(self) -> None:
        if not _CIK_PATTERN.fullmatch(self.cik):
            raise ValueError("cik must be a zero-padded 10-digit identifier")
        if not self.symbol.strip():
            raise ValueError("symbol must not be empty")
        for name, value in (("as_of", self.as_of), ("evaluated_at", self.evaluated_at)):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError(f"{name} must be timezone-aware")
        names = [criterion.name for criterion in self.criteria]
        if len(names) != len(set(names)):
            raise ValueError("criterion names must be unique")
        if set(names) != _REQUIRED_SCREEN_CRITERIA:
            raise ValueError("screen result must include every required criterion exactly once")

    @property
    def qualifies(self) -> bool:
        return all(
            criterion.status is CriterionStatus.PASS for criterion in self.criteria
        )
