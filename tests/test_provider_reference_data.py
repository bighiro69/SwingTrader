from datetime import date, datetime, timezone
import json

from swing_trader.config import Settings
from swing_trader.data.finnhub_calendar import FinnhubEarningsCalendarProvider
from swing_trader.data.sec_reference import SECReferenceDataProvider
from swing_trader.storage.provider_snapshots import SQLiteProviderSnapshotRepository

UTC = timezone.utc


class Transport:
    def __init__(self, payload):
        self.payload = payload
        self.urls = []

    def get(self, url, headers, timeout):
        self.urls.append(url)
        return json.dumps(self.payload).encode()


def test_sec_current_ticker_map_accepts_official_fields_data_shape():
    transport = Transport({"fields": ["cik", "name", "ticker", "exchange"],
        "data": [[320193, "Apple Inc.", "AAPL", "Nasdaq"]]})
    provider = SECReferenceDataProvider(Settings(sec_user_agent="test agent"), transport, minimum_interval=0)
    batch = provider.get_current_ticker_map(symbols=("AAPL",))
    assert batch.complete and batch.mappings[0].cik == "0000320193"
    assert batch.mappings[0].historical_scope == "CURRENT_SNAPSHOT_ONLY"


def test_finnhub_calendar_marks_publication_timestamp_unverified():
    transport = Transport({"earningsCalendar": [{"symbol": "AAPL", "date": "2026-12-23",
        "hour": "bmo", "year": 2026, "quarter": 4}]})
    provider = FinnhubEarningsCalendarProvider(Settings(finnhub_api_key="secret-value"), transport)
    batch = provider.get_calendar(date(2026, 12, 23), date(2026, 12, 23))
    assert len(batch.events) == 1
    assert not batch.events[0].schedule_timestamp_verified


def test_provider_snapshots_are_append_only_and_idempotent(tmp_path):
    repository = SQLiteProviderSnapshotRepository(str(tmp_path / "snapshots.db"))
    timestamp = datetime(2026, 12, 22, tzinfo=UTC)
    first = repository.persist("universe", "alpaca", timestamp, "CURRENT_FORWARD_SNAPSHOT", {"symbols": ["AAPL"]})
    second = repository.persist("universe", "alpaca", timestamp, "CURRENT_FORWARD_SNAPSHOT", {"symbols": ["AAPL"]})
    assert first.snapshot_id == second.snapshot_id
    assert len(repository.list("universe")) == 1

