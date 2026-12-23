import json
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import pytest

from swing_trader.config import Settings
from swing_trader.data.finnhub_earnings import (
    FinnhubAPIError,
    FinnhubConfigurationError,
    FinnhubEarningsProvider,
    FinnhubResponseError,
)
from swing_trader.fundamentals.models import EPSBasis, FundamentalQuality


class MockTransport:
    def __init__(self, response: bytes | Exception) -> None:
        self.response = response
        self.url = ""
        self.calls = 0

    def get(self, url, headers, timeout):
        self.url = url
        self.calls += 1
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def test_finnhub_adapter_parses_records_without_claiming_point_in_time_accuracy() -> None:
    response = json.dumps(
        [
            {
                "symbol": "MSFT",
                "period": "2025-12-31",
                "actual": 4.2,
                "estimate": 4.1,
                "year": 2025,
                "quarter": 4,
            }
        ]
    ).encode()
    transport = MockTransport(response)
    provider = FinnhubEarningsProvider(
        Settings(finnhub_api_key="test-key-never-log"),
        transport=transport,
    )

    batch = provider.get_earnings_surprises("msft")

    assert batch.complete
    observation = batch.observations[0]
    assert observation.actual_eps == Decimal("4.2")
    assert observation.consensus_eps == Decimal("4.1")
    assert observation.eps_basis is EPSBasis.UNKNOWN
    assert observation.reported_at is None
    assert observation.publicly_available_at is None
    assert not observation.point_in_time_supported
    assert observation.quality is FundamentalQuality.INDETERMINATE
    assert urlparse(batch.payload.request_url).path.endswith("/stock/earnings")
    assert "test-key-never-log" not in batch.payload.request_url
    assert "test-key-never-log" not in batch.payload.payload_json
    assert parse_qs(urlparse(batch.payload.request_url).query) == {
        "symbol": ["MSFT"],
        "limit": ["4"],
    }
    query = parse_qs(urlparse(transport.url).query)
    assert query == {
        "symbol": ["MSFT"],
        "limit": ["4"],
        "token": ["test-key-never-log"],
    }


def test_finnhub_adapter_rejects_missing_key_and_invalid_response_shape() -> None:
    no_call = MockTransport(b"[]")
    provider = FinnhubEarningsProvider(Settings(finnhub_api_key=""), transport=no_call)
    with pytest.raises(FinnhubConfigurationError, match="FINNHUB_API_KEY"):
        provider.get_earnings_surprises("MSFT")
    assert no_call.calls == 0

    malformed = FinnhubEarningsProvider(
        Settings(finnhub_api_key="test-key"),
        transport=MockTransport(b'{"error":"unavailable"}'),
    )
    with pytest.raises(FinnhubResponseError, match="JSON array"):
        malformed.get_earnings_surprises("MSFT")


def test_finnhub_http_error_is_propagated_without_request_details() -> None:
    transport = MockTransport(FinnhubAPIError("HTTP 429"))
    provider = FinnhubEarningsProvider(
        Settings(finnhub_api_key="test-key"),
        transport=transport,
    )

    with pytest.raises(FinnhubAPIError, match="429") as error:
        provider.get_earnings_surprises("MSFT")

    assert "test-key" not in str(error.value)


def test_finnhub_partial_response_preserves_valid_rows_and_records_quality_issues() -> None:
    response = json.dumps(
        [
            {
                "symbol": "MSFT",
                "period": "2025-03-31",
                "actual": None,
                "estimate": 3.2,
                "year": 2025,
                "quarter": 3,
            },
            {"symbol": "MSFT", "period": "not-a-date", "actual": 1.0, "estimate": 1.0},
            "malformed-row",
        ]
    ).encode()
    provider = FinnhubEarningsProvider(
        Settings(finnhub_api_key="test-key"),
        transport=MockTransport(response),
    )

    batch = provider.get_earnings_surprises("MSFT")

    assert not batch.complete
    assert len(batch.observations) == 1
    assert batch.observations[0].actual_eps is None
    assert batch.observations[0].quality is FundamentalQuality.INDETERMINATE
    assert {
        issue.code for issue in batch.issues
    } == {
        "incomplete_finnhub_eps_surprise",
        "invalid_finnhub_reporting_period",
        "malformed_finnhub_earnings_record",
    }
