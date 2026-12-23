from datetime import datetime, timezone
from urllib.parse import urlparse, parse_qs

from swing_trader.config import Settings
from swing_trader.data.finnhub_security_reference import FinnhubSecurityReferenceProvider


class _Transport:
    def __init__(self):
        self.urls = []

    def get(self, url, headers, timeout):
        self.urls.append(url)
        return b'[{"symbol":"AAA","type":"Common Stock","exchange":"NASDAQ"},' \
            b'{"symbol":"ETF","type":"Exchange Traded Fund","exchange":"NYSE"},' \
            b'{"symbol":"UNK","exchange":"NASDAQ"}]'


def test_finnhub_classification_requires_explicit_common_stock_type_and_records_provenance():
    transport = _Transport()
    settings = Settings(finnhub_api_key="dummy-for-test", alpaca_api_key="", alpaca_api_secret="",
        sec_user_agent="")
    result, available_at, digest = FinnhubSecurityReferenceProvider(settings, transport).get_classifications(
        ("AAA", "ETF", "UNK", "MISSING"))
    assert set(result) == {"AAA", "ETF"}
    assert result["AAA"].verified and result["AAA"].individual_stock is True
    assert result["ETF"].individual_stock is False and result["ETF"].is_etf is True
    assert result["AAA"].available_at == available_at
    assert len(digest) == 64
    query = parse_qs(urlparse(transport.urls[0]).query)
    assert query["exchange"] == ["US"] and query["token"] == ["dummy-for-test"]
