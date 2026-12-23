"""Current-only Finnhub security type snapshot; never a historical classification source."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from urllib.parse import urlencode

from swing_trader.config import Settings, get_settings
from swing_trader.data.finnhub_earnings import FinnhubConfigurationError
from swing_trader.data.rate_limit import shared_provider_limiter
from swing_trader.data.finnhub_earnings import _UrllibFinnhubTransport
from swing_trader.universe.models import SecurityClassification

UTC = timezone.utc


class FinnhubSecurityReferenceProvider:
    """One-call current US listing directory with exact vendor type field checks."""
    def __init__(self, settings: Settings | None = None, transport=None, *, timeout: float = 20):
        self.settings = settings or get_settings()
        self.transport = transport or _UrllibFinnhubTransport()
        self.timeout = timeout
        self.limiter = shared_provider_limiter("finnhub", self.settings.finnhub_requests_per_minute)

    def get_classifications(self, symbols) -> tuple[dict[str, SecurityClassification], datetime, str]:
        token = self.settings.finnhub_api_key
        if not token:
            raise FinnhubConfigurationError("FINNHUB_API_KEY is required for current security type retrieval")
        query = urlencode({"exchange": "US", "token": token})
        self.limiter.wait()
        body = self.transport.get(f"https://finnhub.io/api/v1/stock/symbol?{query}",
            {"Accept": "application/json"}, self.timeout)
        payload = json.loads(body.decode("utf-8"))
        if not isinstance(payload, list):
            raise ValueError("Finnhub security directory response must be an array")
        retrieved_at = datetime.now(UTC)
        digest = hashlib.sha256(body).hexdigest()
        requested = {symbol.strip().upper() for symbol in symbols}
        result = {}
        for row in payload:
            if not isinstance(row, dict) or not isinstance(row.get("symbol"), str):
                continue
            symbol = row["symbol"].strip().upper()
            if symbol not in requested:
                continue
            security_type = str(row.get("type", "")).strip().casefold()
            exchange = str(row.get("exchange", "")).strip().casefold()
            if not security_type:
                continue
            is_common = security_type == "common stock"
            is_etf = "etf" in security_type or "exchange traded fund" in security_type
            is_otc = "otc" in exchange or "over-the-counter" in exchange
            if is_common and not is_otc:
                result[symbol] = SecurityClassification(symbol, True, False, False, False, None,
                    provider="finnhub_stock_symbol_current", source_id=f"finnhub-symbols:{digest}:{symbol}",
                    available_at=retrieved_at)
            elif is_etf or is_otc:
                result[symbol] = SecurityClassification(symbol, False, is_etf, is_otc, False, None,
                    provider="finnhub_stock_symbol_current", source_id=f"finnhub-symbols:{digest}:{symbol}",
                    available_at=retrieved_at)
        return result, retrieved_at, digest
