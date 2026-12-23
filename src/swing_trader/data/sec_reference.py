from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import ssl
import time
from typing import Mapping, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import certifi

from swing_trader.config import Settings, get_settings

logger = logging.getLogger(__name__)
UTC = timezone.utc
SEC_TICKER_EXCHANGE_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
SEC_DATA_URL = "https://data.sec.gov/submissions/CIK{cik}.json"


class SECReferenceError(RuntimeError):
    pass


class SECReferenceTransport(Protocol):
    def get(self, url: str, headers: Mapping[str, str], timeout: float) -> bytes: ...


class _Transport:
    def __init__(self):
        self.context = ssl.create_default_context(cafile=certifi.where())

    def get(self, url, headers, timeout):
        request = Request(url, headers=dict(headers), method="GET")
        try:
            with urlopen(request, timeout=timeout, context=self.context) as response:
                return response.read()
        except (HTTPError, URLError, TimeoutError) as exc:
            logger.warning("SEC reference-data request failed (%s)", type(exc).__name__)
            raise SECReferenceError(f"SEC reference-data request failed ({type(exc).__name__}).") from exc


@dataclass(frozen=True)
class CurrentTickerMapping:
    ticker: str
    cik: str
    company_name: str
    exchange: str | None
    provider: str
    source_id: str
    available_at: datetime
    historical_scope: str = "CURRENT_SNAPSHOT_ONLY"


@dataclass(frozen=True)
class CurrentTickerMapBatch:
    mappings: tuple[CurrentTickerMapping, ...]
    retrieved_at: datetime
    payload_hash: str
    complete: bool
    issues: tuple[str, ...] = ()


@dataclass(frozen=True)
class CurrentCompanyProfile:
    cik: str
    company_name: str
    tickers: tuple[str, ...]
    exchanges: tuple[str, ...]
    sic_code: str | None
    sic_description: str | None
    provider: str
    source_id: str
    available_at: datetime
    historical_scope: str = "CURRENT_SNAPSHOT_ONLY"


class SECReferenceDataProvider:
    """Read-only SEC current ticker/exchange and SIC profile snapshots."""
    def __init__(self, settings: Settings | None = None, transport: SECReferenceTransport | None = None,
                 *, timeout: float = 20, minimum_interval: float = 0.11):
        self.settings = settings or get_settings()
        if not self.settings.sec_user_agent:
            raise SECReferenceError("SEC_USER_AGENT must be configured")
        self.transport = transport or _Transport()
        self.timeout, self.minimum_interval = timeout, minimum_interval
        self.last_request_started = 0.0

    def get_current_ticker_map(self, *, symbols: tuple[str, ...] | None = None) -> CurrentTickerMapBatch:
        body = self._get(SEC_TICKER_EXCHANGE_URL)
        retrieved = datetime.now(UTC)
        digest = hashlib.sha256(body).hexdigest()
        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SECReferenceError("SEC current ticker map is not valid JSON") from exc
        if isinstance(payload, dict) and isinstance(payload.get("fields"), list) and isinstance(payload.get("data"), list):
            fields = payload["fields"]
            rows = [dict(zip(fields, values)) for values in payload["data"] if isinstance(values, list)]
        elif isinstance(payload, dict):
            rows = list(payload.values())
        else:
            raise SECReferenceError("SEC current ticker map has an unsupported top-level structure")
        requested = {item.upper() for item in symbols} if symbols else None
        mappings, issues = [], []
        for row in rows:
            if not isinstance(row, dict):
                issues.append("malformed row")
                continue
            ticker = row.get("ticker")
            cik = row.get("cik_str", row.get("cik"))
            name = row.get("name", row.get("title"))
            try:
                cik = int(cik)
            except (TypeError, ValueError, OverflowError):
                cik = None
            if not isinstance(ticker, str) or cik is None or not isinstance(name, str):
                issues.append("missing ticker, CIK or company name")
                continue
            ticker = ticker.upper().strip()
            if requested is not None and ticker not in requested:
                continue
            source_id = f"sec-company-tickers-exchange:{digest}:{ticker}"
            mappings.append(CurrentTickerMapping(ticker, f"{cik:010d}", name.strip(),
                row.get("exchange") if isinstance(row.get("exchange"), str) else None,
                "sec_edgar_company_tickers_exchange", source_id, retrieved))
        return CurrentTickerMapBatch(tuple(mappings), retrieved, digest, not issues, tuple(issues))

    def get_current_company_profile(self, cik: str | int) -> CurrentCompanyProfile:
        normalized = str(cik).strip().zfill(10)
        if not normalized.isdigit() or len(normalized) != 10:
            raise ValueError("CIK must be a 1 to 10 digit numeric identifier")
        url = SEC_DATA_URL.format(cik=normalized)
        body = self._get(url)
        retrieved = datetime.now(UTC)
        digest = hashlib.sha256(body).hexdigest()
        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SECReferenceError("SEC submissions profile is not valid JSON") from exc
        if str(payload.get("cik", "")).zfill(10) != normalized:
            raise SECReferenceError("SEC company profile CIK did not match the request")
        return CurrentCompanyProfile(normalized, str(payload.get("name", "")),
            tuple(str(x).upper() for x in payload.get("tickers", ()) if isinstance(x, str)),
            tuple(str(x) for x in payload.get("exchanges", ()) if isinstance(x, str)),
            str(payload["sic"]) if payload.get("sic") is not None else None,
            payload.get("sicDescription") if isinstance(payload.get("sicDescription"), str) else None,
            "sec_edgar_submissions", f"sec-submissions:{digest}", retrieved)

    def _get(self, url: str) -> bytes:
        delay = self.minimum_interval - (time.monotonic() - self.last_request_started)
        if delay > 0:
            time.sleep(delay)
        self.last_request_started = time.monotonic()
        try:
            return self.transport.get(url, {"User-Agent": self.settings.sec_user_agent,
                "Accept": "application/json"}, self.timeout)
        except SECReferenceError:
            raise
        except Exception as exc:
            raise SECReferenceError(f"SEC reference-data request failed ({type(exc).__name__}).") from exc
