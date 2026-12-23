from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from alpaca.common.exceptions import APIError
from alpaca.data.enums import Adjustment, DataFeed
import swing_trader.data.historical_bars as historical_bars
from swing_trader.config import Settings
from swing_trader.data import AlpacaMarketDataClient
from swing_trader.data.historical_bars import HistoricalBarsRetriever, RetrievalStatus

UTC = timezone.utc


def make_bar(
    symbol: str = "AAPL",
    day: int = 3,
    *,
    timestamp: datetime | None = None,
    open_price: float = 10.0,
    high: float = 12.0,
    low: float = 9.0,
    close: float = 11.0,
    volume: float = 100.0,
    vwap: float | None = 10.5,
    trade_count: float | None = 25.0,
) -> SimpleNamespace:
    return SimpleNamespace(
        symbol=symbol,
        timestamp=timestamp or datetime(2024, 1, day, tzinfo=UTC),
        open=open_price,
        high=high,
        low=low,
        close=close,
        volume=volume,
        vwap=vwap,
        trade_count=trade_count,
    )


def make_client(mock_sdk: Mock) -> AlpacaMarketDataClient:
    settings = Settings(
        alpaca_api_key="test-key",
        alpaca_api_secret="test-secret",
        alpaca_paper=True,
        alpaca_data_feed="iex",
    )
    return AlpacaMarketDataClient(settings=settings, client=mock_sdk)


def response(**symbols: list[SimpleNamespace]) -> SimpleNamespace:
    return SimpleNamespace(data=symbols)


def test_retrieves_one_symbol_and_normalizes_daily_bar() -> None:
    mock_sdk = Mock()
    mock_sdk.get_stock_bars.return_value = response(AAPL=[make_bar()])

    result = make_client(mock_sdk).get_daily_bars(
        "aapl", date(2024, 1, 3), date(2024, 1, 3)
    )

    assert result.status is RetrievalStatus.SUCCESS
    symbol_result = result.symbols["AAPL"]
    assert symbol_result.status is RetrievalStatus.SUCCESS
    assert symbol_result.bars[0].symbol == "AAPL"
    assert symbol_result.bars[0].timestamp == datetime(2024, 1, 3, tzinfo=UTC)
    assert symbol_result.bars[0].vwap == 10.5
    assert symbol_result.bars[0].trade_count == 25
    request = mock_sdk.get_stock_bars.call_args.args[0]
    assert request.symbol_or_symbols == ["AAPL"]
    assert request.adjustment is Adjustment.SPLIT
    request_fields = request.to_request_fields()
    assert request_fields["start"] == "2024-01-03T00:00:00+00:00"
    assert request_fields["end"] == "2024-01-04T00:00:00+00:00"
    assert request_fields["adjustment"] is Adjustment.SPLIT


def test_retrieves_multiple_symbols_in_one_request() -> None:
    mock_sdk = Mock()
    mock_sdk.get_stock_bars.return_value = response(
        AAPL=[make_bar("AAPL")],
        MSFT=[make_bar("MSFT")],
    )

    result = make_client(mock_sdk).get_daily_bars(
        ["AAPL", "MSFT"], date(2024, 1, 3), date(2024, 1, 3)
    )

    assert result.status is RetrievalStatus.SUCCESS
    assert set(result.symbols) == {"AAPL", "MSFT"}
    assert mock_sdk.get_stock_bars.call_count == 1
    assert mock_sdk.get_stock_bars.call_args.args[0].symbol_or_symbols == ["AAPL", "MSFT"]
    assert (
        mock_sdk.get_stock_bars.call_args.args[0].adjustment
        is Adjustment.SPLIT
    )


def test_large_symbol_list_is_chunked_by_configured_batch_size() -> None:
    mock_sdk = Mock()
    mock_sdk.get_stock_bars.side_effect = [
        response(AAPL=[make_bar("AAPL")], MSFT=[make_bar("MSFT")]),
        response(NVDA=[make_bar("NVDA")]),
    ]

    result = make_client(mock_sdk).get_daily_bars(
        ["AAPL", "MSFT", "NVDA"],
        date(2024, 1, 3),
        date(2024, 1, 3),
        batch_size=2,
    )

    assert result.status is RetrievalStatus.SUCCESS
    assert mock_sdk.get_stock_bars.call_count == 2
    assert mock_sdk.get_stock_bars.call_args_list[0].args[0].symbol_or_symbols == [
        "AAPL",
        "MSFT",
    ]
    assert mock_sdk.get_stock_bars.call_args_list[1].args[0].symbol_or_symbols == ["NVDA"]


def test_empty_symbol_list_returns_failure_without_api_call() -> None:
    mock_sdk = Mock()

    result = make_client(mock_sdk).get_daily_bars([], date(2024, 1, 3), date(2024, 1, 3))

    assert result.status is RetrievalStatus.FAILURE
    assert result.issues == ("No symbols were requested.",)
    mock_sdk.get_stock_bars.assert_not_called()


def test_invalid_symbol_does_not_prevent_valid_symbol_success() -> None:
    mock_sdk = Mock()
    mock_sdk.get_stock_bars.return_value = response(AAPL=[make_bar()])

    result = make_client(mock_sdk).get_daily_bars(
        ["bad symbol", "AAPL"], date(2024, 1, 3), date(2024, 1, 3)
    )

    assert result.status is RetrievalStatus.PARTIAL
    assert result.symbols["BAD SYMBOL"].status is RetrievalStatus.FAILURE
    assert result.symbols["BAD SYMBOL"].completeness_established is False
    assert result.symbols["BAD SYMBOL"].coverage_notes
    assert result.symbols["AAPL"].status is RetrievalStatus.SUCCESS
    assert mock_sdk.get_stock_bars.call_args.args[0].symbol_or_symbols == ["AAPL"]


def test_partial_symbol_response_preserves_successful_results() -> None:
    mock_sdk = Mock()
    mock_sdk.get_stock_bars.return_value = response(AAPL=[make_bar()])

    result = make_client(mock_sdk).get_daily_bars(
        ["AAPL", "MSFT"], date(2024, 1, 3), date(2024, 1, 3)
    )

    assert result.status is RetrievalStatus.PARTIAL
    assert result.symbols["AAPL"].status is RetrievalStatus.SUCCESS
    assert result.symbols["MSFT"].status is RetrievalStatus.FAILURE
    assert "No historical bars" in result.symbols["MSFT"].issues[0]


def test_no_data_is_failure_and_does_not_invent_bars() -> None:
    mock_sdk = Mock()
    mock_sdk.get_stock_bars.return_value = response()

    result = make_client(mock_sdk).get_daily_bars(
        "AAPL", date(2024, 1, 3), date(2024, 1, 3)
    )

    assert result.status is RetrievalStatus.FAILURE
    assert result.symbols["AAPL"].bars == ()
    symbol_result = result.symbols["AAPL"]
    assert symbol_result.missing_sessions == ()
    assert symbol_result.unverified_sessions == (date(2024, 1, 3),)
    assert symbol_result.completeness_established is False
    assert "Historical completeness is unverified" in symbol_result.coverage_notes[0]


def test_duplicate_timestamps_are_reported_and_not_returned_twice() -> None:
    mock_sdk = Mock()
    mock_sdk.get_stock_bars.return_value = response(
        AAPL=[make_bar(), make_bar(close=11.5)]
    )

    result = make_client(mock_sdk).get_daily_bars(
        "AAPL", date(2024, 1, 3), date(2024, 1, 3)
    )

    symbol_result = result.symbols["AAPL"]
    assert result.status is RetrievalStatus.PARTIAL
    assert len(symbol_result.bars) == 1
    assert any("Duplicate bar timestamp" in issue for issue in symbol_result.issues)


@pytest.mark.parametrize(
    "bar",
    [
        make_bar(open_price=0),
        make_bar(high=8),
        make_bar(low=13),
        make_bar(volume=-1),
    ],
)
def test_invalid_ohlcv_values_are_skipped(bar: SimpleNamespace) -> None:
    mock_sdk = Mock()
    mock_sdk.get_stock_bars.return_value = response(AAPL=[bar])

    result = make_client(mock_sdk).get_daily_bars(
        "AAPL", date(2024, 1, 3), date(2024, 1, 3)
    )

    assert result.status is RetrievalStatus.FAILURE
    assert result.symbols["AAPL"].bars == ()
    assert any("Invalid bar skipped" in issue for issue in result.symbols["AAPL"].issues)


def test_missing_expected_session_between_returned_bars_is_reported() -> None:
    mock_sdk = Mock()
    mock_sdk.get_stock_bars.return_value = response(
        AAPL=[make_bar(day=3), make_bar(day=5)]
    )

    result = make_client(mock_sdk).get_daily_bars(
        "AAPL", date(2024, 1, 3), date(2024, 1, 5)
    )

    symbol_result = result.symbols["AAPL"]
    assert result.status is RetrievalStatus.PARTIAL
    assert symbol_result.missing_sessions == (date(2024, 1, 4),)
    assert symbol_result.unverified_leading_sessions == ()
    assert symbol_result.unverified_trailing_sessions == ()
    assert symbol_result.completeness_established is False


def test_leading_and_trailing_sessions_are_unverified_not_missing() -> None:
    mock_sdk = Mock()
    mock_sdk.get_stock_bars.return_value = response(
        AAPL=[make_bar(day=3), make_bar(day=4)]
    )

    result = make_client(mock_sdk).get_daily_bars(
        "AAPL", date(2024, 1, 2), date(2024, 1, 5)
    )

    symbol_result = result.symbols["AAPL"]
    assert result.status is RetrievalStatus.SUCCESS
    assert symbol_result.missing_sessions == ()
    assert symbol_result.unverified_leading_sessions == (date(2024, 1, 2),)
    assert symbol_result.unverified_trailing_sessions == (date(2024, 1, 5),)
    assert symbol_result.completeness_established is False
    assert any("before the first returned bar" in note for note in symbol_result.coverage_notes)
    assert any("after the last returned bar" in note for note in symbol_result.coverage_notes)


def test_weekends_and_market_holidays_are_not_missing_sessions() -> None:
    mock_sdk = Mock()
    mock_sdk.get_stock_bars.return_value = response(
        AAPL=[
            make_bar(day=27, timestamp=datetime(2024, 11, 27, tzinfo=UTC)),
            make_bar(day=29, timestamp=datetime(2024, 11, 29, tzinfo=UTC)),
        ]
    )

    result = make_client(mock_sdk).get_daily_bars(
        "AAPL", date(2024, 11, 27), date(2024, 11, 29)
    )

    assert result.status is RetrievalStatus.SUCCESS
    assert result.symbols["AAPL"].missing_sessions == ()


def test_timezone_aware_bar_timestamp_is_normalized_to_utc() -> None:
    mock_sdk = Mock()
    local_timestamp = datetime.fromisoformat("2024-01-03T00:00:00-05:00")
    mock_sdk.get_stock_bars.return_value = response(
        AAPL=[make_bar(timestamp=local_timestamp)]
    )

    result = make_client(mock_sdk).get_daily_bars(
        "AAPL", date(2024, 1, 3), date(2024, 1, 3)
    )

    assert result.status is RetrievalStatus.SUCCESS
    assert result.symbols["AAPL"].bars[0].timestamp == datetime(
        2024, 1, 3, 5, tzinfo=UTC
    )


def test_current_incomplete_session_bar_is_excluded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        historical_bars,
        "_utc_now",
        lambda: datetime(2024, 1, 4, 15, tzinfo=UTC),
    )
    mock_sdk = Mock()
    mock_sdk.get_stock_bars.return_value = response(
        AAPL=[make_bar(day=3), make_bar(day=4)]
    )

    result = make_client(mock_sdk).get_daily_bars(
        "AAPL", date(2024, 1, 3), date(2024, 1, 4)
    )

    symbol_result = result.symbols["AAPL"]
    assert result.status is RetrievalStatus.PARTIAL
    assert [bar.timestamp.date() for bar in symbol_result.bars] == [date(2024, 1, 3)]
    assert any("outside the requested completed" in issue for issue in symbol_result.issues)


@pytest.mark.parametrize(
    ("now", "expected_status", "expected_bar_count"),
    [
        (datetime(2024, 11, 29, 17, 30, tzinfo=UTC), RetrievalStatus.FAILURE, 0),
        (datetime(2024, 11, 29, 18, 5, tzinfo=UTC), RetrievalStatus.SUCCESS, 1),
    ],
)
def test_early_close_defines_when_current_session_is_complete(
    monkeypatch: pytest.MonkeyPatch,
    now: datetime,
    expected_status: RetrievalStatus,
    expected_bar_count: int,
) -> None:
    monkeypatch.setattr(historical_bars, "_utc_now", lambda: now)
    mock_sdk = Mock()
    mock_sdk.get_stock_bars.return_value = response(
        AAPL=[make_bar(timestamp=datetime(2024, 11, 29, tzinfo=UTC))]
    )

    result = make_client(mock_sdk).get_daily_bars(
        "AAPL", date(2024, 11, 29), date(2024, 11, 29)
    )

    assert result.status is expected_status
    assert len(result.symbols["AAPL"].bars) == expected_bar_count


def test_start_after_end_is_rejected() -> None:
    mock_sdk = Mock()

    with pytest.raises(ValueError, match="start must be on or before end"):
        make_client(mock_sdk).get_daily_bars(
            "AAPL", date(2024, 1, 4), date(2024, 1, 3)
        )

    mock_sdk.get_stock_bars.assert_not_called()


def test_batch_size_cannot_exceed_configured_safe_limit() -> None:
    mock_sdk = Mock()

    with pytest.raises(ValueError, match="batch_size must be between"):
        make_client(mock_sdk).get_daily_bars(
            "AAPL", date(2024, 1, 3), date(2024, 1, 3), batch_size=101
        )

    mock_sdk.get_stock_bars.assert_not_called()


def test_failed_batch_falls_back_to_individual_symbol_requests() -> None:
    mock_sdk = Mock()
    mock_sdk.get_stock_bars.side_effect = [
        APIError('{"code":"internal","message":"error"}', http_error=Mock(response=Mock(status_code=500))),
        response(AAPL=[make_bar("AAPL")]),
        response(MSFT=[make_bar("MSFT")]),
    ]

    result = make_client(mock_sdk).get_daily_bars(
        ["AAPL", "MSFT"], date(2024, 1, 3), date(2024, 1, 3)
    )

    assert result.status is RetrievalStatus.SUCCESS
    assert mock_sdk.get_stock_bars.call_count == 3
    assert all(
        call.args[0].adjustment is Adjustment.SPLIT
        for call in mock_sdk.get_stock_bars.call_args_list
    )


def test_rate_limit_marks_batch_failed_without_retrying() -> None:
    mock_sdk = Mock()
    mock_sdk.get_stock_bars.side_effect = APIError(
        '{"code":"rate_limit","message":"too many requests"}',
        http_error=Mock(response=Mock(status_code=429)),
    )

    result = make_client(mock_sdk).get_daily_bars(
        ["AAPL", "MSFT", "NVDA"],
        date(2024, 1, 3),
        date(2024, 1, 3),
        batch_size=1,
    )

    assert result.status is RetrievalStatus.FAILURE
    assert result.symbols["AAPL"].issues == ("Alpaca rate limit reached.",)
    assert result.symbols["MSFT"].issues == (
        "Request not attempted because an earlier batch was rate-limited.",
    )
    assert result.symbols["NVDA"].issues == (
        "Request not attempted because an earlier batch was rate-limited.",
    )
    assert all(not symbol_result.missing_sessions for symbol_result in result.symbols.values())
    mock_sdk.get_stock_bars.assert_called_once()


def test_one_symbol_api_failure_does_not_invalidate_other_symbol() -> None:
    mock_sdk = Mock()
    mock_sdk.get_stock_bars.side_effect = [
        APIError('{"code":"internal","message":"error"}', http_error=Mock(response=Mock(status_code=500))),
        response(AAPL=[make_bar("AAPL")]),
        APIError('{"code":"not_found","message":"error"}', http_error=Mock(response=Mock(status_code=404))),
    ]

    result = make_client(mock_sdk).get_daily_bars(
        ["AAPL", "MSFT"], date(2024, 1, 3), date(2024, 1, 3)
    )

    assert result.status is RetrievalStatus.PARTIAL
    assert result.symbols["AAPL"].status is RetrievalStatus.SUCCESS
    assert result.symbols["MSFT"].status is RetrievalStatus.FAILURE


def test_sip_request_is_explicit_and_end_is_clamped_to_alpaca_delay():
    mock_sdk = Mock()
    close = datetime(2025, 1, 10, 21, 0, tzinfo=UTC)
    now = close + timedelta(minutes=15)
    mock_sdk.get_stock_bars.return_value = response(AAPL=[make_bar(
        timestamp=datetime(2025, 1, 10, 5, 0, tzinfo=UTC))])
    retriever = HistoricalBarsRetriever(mock_sdk, DataFeed.SIP, now_provider=lambda: now)

    result = retriever.retrieve("AAPL", date(2025, 1, 10), date(2025, 1, 10))

    request = mock_sdk.get_stock_bars.call_args.args[0]
    fields = request.to_request_fields()
    assert fields["feed"] is DataFeed.SIP
    assert fields["end"] == close.isoformat()
    assert result.request_end_at == close
    assert result.retrieved_at == now
    assert result.configuration.feed == "sip"
    assert result.configuration.availability_delay_seconds == 900


def test_sip_request_refuses_naive_clock_and_too_short_configured_delay():
    mock_sdk = Mock()
    with pytest.raises(ValueError, match="cannot be shorter"):
        HistoricalBarsRetriever(mock_sdk, DataFeed.SIP,
            availability_delay=timedelta(minutes=14))
    retriever = HistoricalBarsRetriever(mock_sdk, DataFeed.SIP,
        now_provider=lambda: datetime(2025, 1, 10, 21, 15))
    with pytest.raises(ValueError, match="timezone-aware"):
        retriever.retrieve("AAPL", date(2025, 1, 10), date(2025, 1, 10))
    mock_sdk.get_stock_bars.assert_not_called()
