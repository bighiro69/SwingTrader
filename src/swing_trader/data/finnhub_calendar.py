from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
import ssl
from typing import Mapping, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import certifi

from swing_trader.config import Settings, get_settings

logger = logging.getLogger(__name__)
UTC = timezone.utc
BASE_URL = "https://finnhub.io/api/v1"
ENDPOINT = "/calendar/earnings"


class EarningsCalendarError(RuntimeError):
    pass


class EarningsCalendarTransport(Protocol):
    def get(self, url: str, headers: Mapping[str, str], timeout: float) -> bytes: ...


class _Transport:
    def __init__(self):
        self.context = ssl.create_default_context(cafile=certifi.where())

    def get(self, url, headers, timeout):
        try:
            with urlopen(Request(url, headers=dict(headers), method="GET"),
                         timeout=timeout, context=self.context) as response:
                return response.read()
        except (HTTPError, URLError, TimeoutError) as exc:
            logger.warning("Finnhub calendar request failed (%s)", type(exc).__name__)
            raise EarningsCalendarError(f"Finnhub earnings calendar request failed ({type(exc).__name__}).") from exc


@dataclass(frozen=True)
class EarningsCalendarEvent:
    symbol: str
    session_date: date
    timing: str
    fiscal_year: int | None
    fiscal_quarter: int | None
    source: str
    source_id: str
    snapshot_available_at: datetime
    retrieval_timestamp: datetime
    schedule_timestamp_verified: bool = False


@dataclass(frozen=True)
class EarningsCalendarBatch:
    events: tuple[EarningsCalendarEvent, ...]
    requested_start: date
    requested_end: date
    retrieved_at: datetime
    payload_hash: str
    source: str
    coverage_scope: str
    complete: bool
    issues: tuple[str, ...] = ()


class FinnhubEarningsCalendarProvider:
    """Finnhub earnings-calendar snapshot reader (not a historical PIT calendar)."""
    def __init__(self, settings: Settings | None = None,
                 transport: EarningsCalendarTransport | None = None, *, timeout: float = 20):
        self.settings = settings or get_settings()
        self.transport = transport or _Transport()
        self.timeout = timeout
        from swing_trader.data.rate_limit import shared_provider_limiter
        self._limiter = shared_provider_limiter("finnhub", self.settings.finnhub_requests_per_minute)

    def get_calendar(self, start: date, end: date, *, symbol: str | None = None) -> EarningsCalendarBatch:
        if start > end:
            raise ValueError("start must be on or before end")
        if not self.settings.finnhub_api_key:
            raise EarningsCalendarError("FINNHUB_API_KEY is required for earnings-calendar retrieval")
        params = {"from": start.isoformat(), "to": end.isoformat(), "international": "false",
            "token": self.settings.finnhub_api_key}
        if symbol:
            params["symbol"] = symbol.strip().upper()
        url = f"{BASE_URL}{ENDPOINT}?{urlencode(params)}"
        try:
            self._limiter.wait()
            body = self.transport.get(url, {"Accept": "application/json"}, self.timeout)
        except EarningsCalendarError:
            raise
        except Exception as exc:
            raise EarningsCalendarError(f"Finnhub earnings calendar failed ({type(exc).__name__}).") from exc
        retrieved = datetime.now(UTC)
        digest = hashlib.sha256(body).hexdigest()
        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EarningsCalendarError("Finnhub earnings calendar returned invalid JSON") from exc
        rows = payload.get("earningsCalendar") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise EarningsCalendarError("Finnhub calendar response lacks an earningsCalendar array")
        events, issues = [], []
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                issues.append(f"record {index} malformed")
                continue
            try:
                row_date = date.fromisoformat(row["date"])
                row_symbol = str(row["symbol"]).strip().upper()
                timing = str(row["hour"]).strip().lower()
                if not row_symbol or timing not in {"bmo", "amc", "dmh", "unknown"}:
                    raise ValueError("symbol or release timing invalid")
                if not start <= row_date <= end:
                    issues.append(f"record {index} outside requested date interval")
                    continue
                fiscal_year = _optional_int(row.get("year"))
                fiscal_quarter = _optional_int(row.get("quarter"))
                events.append(EarningsCalendarEvent(row_symbol, row_date, timing,
                    fiscal_year, fiscal_quarter, "finnhub_earnings_calendar",
                    f"finnhub-calendar:{digest}:{row_symbol}:{row_date.isoformat()}",
                    retrieved, retrieved, False))
            except (KeyError, TypeError, ValueError) as exc:
                issues.append(f"record {index} invalid ({type(exc).__name__})")
        # Historical endpoint availability is tier-limited. A successful response does
        # not certify that an absent symbol/date has no scheduled earnings.
        scope = "CURRENT_FORWARD_SNAPSHOT" if end >= retrieved.date() else "HISTORICAL_ENDPOINT_UNVERIFIED"
        return EarningsCalendarBatch(tuple(sorted(events, key=lambda x: (x.session_date, x.symbol))),
            start, end, retrieved, digest, "finnhub", scope, not issues, tuple(issues))


def _optional_int(value) -> int | None:
    if value is None:
        return None
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result > 0 else None
