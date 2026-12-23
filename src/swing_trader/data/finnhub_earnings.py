from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
import re
import ssl
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import certifi

from swing_trader.config import Settings, get_settings
from swing_trader.fundamentals.models import (
    EPSBasis,
    EarningsSurpriseBatch,
    EarningsSurpriseObservation,
    EarningsSurprisePayload,
    FundamentalDataIssue,
    FundamentalQuality,
)


logger = logging.getLogger(__name__)
UTC = timezone.utc
FINNHUB_BASE_URL = "https://finnhub.io/api/v1"
EARNINGS_ENDPOINT = "/stock/earnings"
_SYMBOL_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9.-]{0,14}$")


class FinnhubProviderError(RuntimeError):
    """Base error for Finnhub earnings-surprise retrieval."""


class FinnhubConfigurationError(FinnhubProviderError):
    """Finnhub API key is missing or invalid."""


class FinnhubAPIError(FinnhubProviderError):
    """Finnhub returned an HTTP error."""


class FinnhubConnectionError(FinnhubProviderError):
    """Finnhub could not be reached."""


class FinnhubResponseError(FinnhubProviderError):
    """Finnhub returned a malformed response."""


class FinnhubJSONTransport(Protocol):
    def get(self, url: str, headers: Mapping[str, str], timeout: float) -> bytes: ...


class _UrllibFinnhubTransport:
    def __init__(self) -> None:
        self._ssl_context = ssl.create_default_context(cafile=certifi.where())

    def get(self, url: str, headers: Mapping[str, str], timeout: float) -> bytes:
        request = Request(url, headers=dict(headers), method="GET")
        try:
            with urlopen(request, timeout=timeout, context=self._ssl_context) as response:
                return response.read()
        except HTTPError as exc:
            logger.warning("Finnhub earnings request failed with HTTP %s", exc.code)
            raise FinnhubAPIError(
                f"Finnhub returned HTTP {exc.code} for earnings endpoint."
            ) from exc
        except URLError as exc:
            logger.error(
                "Finnhub earnings connection failed (%s)",
                _connection_failure_category(exc.reason),
            )
            raise FinnhubConnectionError(
                f"Finnhub earnings connection failed: "
                f"{_connection_failure_category(exc.reason)}."
            ) from exc
        except TimeoutError as exc:
            logger.error("Finnhub earnings connection timed out")
            raise FinnhubConnectionError(
                "Finnhub earnings connection failed: connection timed out."
            ) from exc


class FinnhubEarningsProvider:
    """Read-only Finnhub adapter for historical quarterly EPS surprise records."""

    def __init__(
        self,
        settings: Settings | None = None,
        transport: FinnhubJSONTransport | None = None,
        *,
        timeout: float = 20.0,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self._settings = settings or get_settings()
        self._transport = transport or _UrllibFinnhubTransport()
        self._timeout = timeout
        from swing_trader.data.rate_limit import shared_provider_limiter
        self._limiter = shared_provider_limiter("finnhub", self._settings.finnhub_requests_per_minute)

    def get_earnings_surprises(
        self,
        symbol: str,
        *,
        limit: int = 4,
    ) -> EarningsSurpriseBatch:
        normalized_symbol = symbol.strip().upper()
        if not _SYMBOL_PATTERN.fullmatch(normalized_symbol):
            raise ValueError("symbol is invalid")
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        api_key = self._settings.finnhub_api_key
        if not api_key:
            raise FinnhubConfigurationError(
                "FINNHUB_API_KEY is required for Finnhub earnings-surprise retrieval."
            )

        query = urlencode(
            {"symbol": normalized_symbol, "limit": limit, "token": api_key}
        )
        url = f"{FINNHUB_BASE_URL}{EARNINGS_ENDPOINT}?{query}"
        try:
            self._limiter.wait()
            body = self._transport.get(
                url,
                {"Accept": "application/json"},
                self._timeout,
            )
        except FinnhubProviderError:
            raise
        except OSError as exc:
            logger.error("Finnhub earnings transport failed")
            raise FinnhubConnectionError(
                "Finnhub earnings transport failed for endpoint stock/earnings."
            ) from exc

        retrieved_at = datetime.now(UTC)
        try:
            text = body.decode("utf-8")
            response = json.loads(text, parse_float=Decimal)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FinnhubResponseError(
                "Finnhub returned invalid JSON for earnings endpoint."
            ) from exc
        if not isinstance(response, list):
            raise FinnhubResponseError(
                "Finnhub earnings response must be a JSON array."
            )

        payload_hash = hashlib.sha256(body).hexdigest()
        payload = EarningsSurprisePayload(
            symbol=normalized_symbol,
            endpoint=EARNINGS_ENDPOINT,
            request_url=(
                f"{FINNHUB_BASE_URL}{EARNINGS_ENDPOINT}?"
                f"{urlencode({'symbol': normalized_symbol, 'limit': limit})}"
            ),
            retrieved_at=retrieved_at,
            payload_hash=payload_hash,
            payload_json=text,
        )
        observations: list[EarningsSurpriseObservation] = []
        issues: list[FundamentalDataIssue] = []
        complete = True
        for index, row in enumerate(response):
            if not isinstance(row, Mapping):
                issues.append(
                    FundamentalDataIssue(
                        code="malformed_finnhub_earnings_record",
                        message=f"Finnhub earnings record {index} is not an object.",
                        source_payload_hash=payload_hash,
                    )
                )
                complete = False
                continue
            row_symbol = row.get("symbol")
            if isinstance(row_symbol, str) and row_symbol.strip().upper() != normalized_symbol:
                issues.append(
                    FundamentalDataIssue(
                        code="finnhub_symbol_mismatch",
                        message="Finnhub earnings record symbol does not match the request.",
                        source_payload_hash=payload_hash,
                    )
                )
                complete = False
                continue
            try:
                reporting_period = date.fromisoformat(_required_text(row, "period"))
            except (TypeError, ValueError) as exc:
                issues.append(
                    FundamentalDataIssue(
                        code="invalid_finnhub_reporting_period",
                        message=f"Finnhub earnings record {index} has an invalid period.",
                        source_payload_hash=payload_hash,
                    )
                )
                complete = False
                continue

            actual_eps, actual_issue = _optional_decimal(row.get("actual"))
            consensus_eps, consensus_issue = _optional_decimal(row.get("estimate"))
            record_issues = [
                issue for issue in (actual_issue, consensus_issue) if issue is not None
            ]
            record_issues.append(
                "Finnhub's earnings-surprise response does not identify GAAP diluted versus non-GAAP EPS basis."
            )
            record_issues.append(
                "Finnhub's historical earnings-surprise response provides reporting periods but no public release timestamp."
            )
            quality = FundamentalQuality.INDETERMINATE
            if actual_issue or consensus_issue:
                complete = False
                issues.append(
                    FundamentalDataIssue(
                        code="incomplete_finnhub_eps_surprise",
                        message="Actual or consensus EPS is missing or invalid.",
                        source_payload_hash=payload_hash,
                    )
                )
            year = _optional_positive_int(row.get("year"))
            quarter = _optional_quarter(row.get("quarter"))
            if row.get("quarter") is not None and quarter is None:
                record_issues.append("Finnhub fiscal quarter is invalid.")
            if row.get("year") is not None and year is None:
                record_issues.append("Finnhub fiscal year is invalid.")
            observations.append(
                EarningsSurpriseObservation(
                    symbol=normalized_symbol,
                    reporting_period=reporting_period,
                    fiscal_year=year,
                    fiscal_quarter=quarter,
                    actual_eps=actual_eps,
                    consensus_eps=consensus_eps,
                    eps_basis=EPSBasis.UNKNOWN,
                    reported_at=None,
                    publicly_available_at=None,
                    retrieved_at=retrieved_at,
                    provider="finnhub",
                    source_endpoint=EARNINGS_ENDPOINT,
                    source_payload_hash=payload_hash,
                    point_in_time_supported=False,
                    quality=quality,
                    quality_issues=tuple(record_issues),
                )
            )

        by_period: dict[date, list[EarningsSurpriseObservation]] = defaultdict(list)
        for observation in observations:
            by_period[observation.reporting_period].append(observation)
        for period, rows in by_period.items():
            if len(rows) > 1:
                issues.append(
                    FundamentalDataIssue(
                        code="duplicate_finnhub_reporting_period",
                        message=(
                            f"Finnhub returned multiple earnings-surprise records "
                            f"for reporting period {period.isoformat()}."
                        ),
                        source_payload_hash=payload_hash,
                    )
                )
                complete = False

        observations.sort(key=lambda item: item.reporting_period, reverse=True)
        return EarningsSurpriseBatch(
            symbol=normalized_symbol,
            observations=tuple(observations[:limit]),
            payload=payload,
            issues=tuple(issues),
            complete=complete,
        )


def _required_text(row: Mapping[str, object], key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} is missing")
    return value.strip()


def _optional_decimal(value: object) -> tuple[Decimal | None, str | None]:
    if value is None:
        return None, "EPS value is missing."
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None, "EPS value is invalid."
    if not result.is_finite():
        return None, "EPS value is not finite."
    return result, None


def _optional_positive_int(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        result = value
    elif isinstance(value, Decimal) and value == value.to_integral_value():
        result = int(value)
    elif isinstance(value, str) and value.isdigit():
        result = int(value)
    else:
        return None
    return result if result > 0 else None


def _optional_quarter(value: object) -> int | None:
    result = _optional_positive_int(value)
    return result if result in range(1, 5) else None


def _connection_failure_category(reason: object) -> str:
    if isinstance(reason, ssl.SSLCertVerificationError):
        return "TLS certificate verification failed"
    if isinstance(reason, ssl.SSLError):
        return "TLS handshake failed"
    if isinstance(reason, TimeoutError):
        return "connection timed out"
    return f"network error ({type(reason).__name__})"
