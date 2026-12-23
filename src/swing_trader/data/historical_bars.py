from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from enum import StrEnum
import logging
import math
import re
from typing import Mapping, Sequence
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
from alpaca.common.exceptions import APIError
from alpaca.data import StockHistoricalDataClient
from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame

from swing_trader.config import HISTORICAL_PRICE_ADJUSTMENT


logger = logging.getLogger(__name__)
UTC = timezone.utc
NEW_YORK = ZoneInfo("America/New_York")
SYMBOL_PATTERN = re.compile(r"^[A-Z][A-Z0-9]*(?:[.-][A-Z0-9]+)*$")
DEFAULT_SYMBOL_BATCH_SIZE = 100
MAX_SYMBOLS_PER_REQUEST = 100


class RetrievalStatus(StrEnum):
    SUCCESS = "success"
    PARTIAL = "partial"
    FAILURE = "failure"


@dataclass(frozen=True)
class HistoricalDataConfiguration:
    provider: str = "alpaca"
    feed: str = "iex"
    adjustment: str = HISTORICAL_PRICE_ADJUSTMENT
    timeframe: str = "1Day"
    availability_delay_seconds: int | None = None

    def __post_init__(self) -> None:
        delay = self.availability_delay_seconds
        if delay is None:
            delay = 900 if self.feed.lower() == "sip" else 0
            object.__setattr__(self, "availability_delay_seconds", delay)
        if delay < 0:
            raise ValueError("availability_delay_seconds must be nonnegative")


@dataclass(frozen=True)
class DailyBar:
    symbol: str
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    vwap: float | None = None
    trade_count: int | None = None


@dataclass(frozen=True)
class SymbolBarsResult:
    symbol: str
    status: RetrievalStatus
    bars: tuple[DailyBar, ...] = ()
    issues: tuple[str, ...] = ()
    # Missing sessions are only gaps strictly between the first and last bar.
    missing_sessions: tuple[date, ...] = ()
    unverified_leading_sessions: tuple[date, ...] = ()
    unverified_trailing_sessions: tuple[date, ...] = ()
    unverified_sessions: tuple[date, ...] = ()
    completeness_established: bool = False
    coverage_notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class HistoricalBarsResult:
    status: RetrievalStatus
    symbols: Mapping[str, SymbolBarsResult]
    issues: tuple[str, ...] = ()
    configuration: HistoricalDataConfiguration = field(
        default_factory=HistoricalDataConfiguration
    )
    request_end_at: datetime | None = None
    retrieved_at: datetime | None = None


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _date_boundary(value: date, *, end_exclusive: bool = False) -> datetime:
    if not isinstance(value, date) or isinstance(value, datetime):
        raise ValueError("start and end must be calendar dates, not datetimes")
    boundary_date = value + timedelta(days=1) if end_exclusive else value
    return datetime.combine(boundary_date, time.min, tzinfo=UTC)


def completed_trading_sessions(
    start: date,
    end: date,
    *,
    now: datetime | None = None,
    calendar=None,
) -> set[date]:
    if not isinstance(start, date) or isinstance(start, datetime):
        raise ValueError("start must be a calendar date, not a datetime")
    if not isinstance(end, date) or isinstance(end, datetime):
        raise ValueError("end must be a calendar date, not a datetime")
    if start > end:
        raise ValueError("start must be on or before end")

    calendar = calendar or xcals.get_calendar("XNYS")
    now = now or _utc_now()
    today_new_york = now.astimezone(NEW_YORK).date()
    sessions = calendar.sessions_in_range(start.isoformat(), end.isoformat())
    completed: set[date] = set()
    for session in sessions:
        session_date = session.date()
        if session_date > today_new_york:
            continue
        if session_date == today_new_york:
            session_close = calendar.session_close(session).to_pydatetime()
            if now < session_close:
                continue
        completed.add(session_date)
    return completed


class HistoricalBarsRetriever:
    """Fetch and validate daily bars using an existing Alpaca data client."""

    def __init__(
        self,
        client: StockHistoricalDataClient,
        feed: DataFeed,
        batch_size: int = DEFAULT_SYMBOL_BATCH_SIZE,
        *,
        now_provider=None,
        sip_minimum_query_delay: timedelta = timedelta(minutes=15),
        availability_delay: timedelta | None = None,
        rate_limiter=None,
    ) -> None:
        if not 1 <= batch_size <= MAX_SYMBOLS_PER_REQUEST:
            raise ValueError(
                f"batch_size must be between 1 and {MAX_SYMBOLS_PER_REQUEST}"
            )
        self._client = client
        if rate_limiter is None:
            from swing_trader.data.rate_limit import shared_provider_limiter
            rate_limiter = shared_provider_limiter("alpaca_historical", 200)
        self._rate_limiter = rate_limiter
        self._feed = feed
        self._batch_size = batch_size
        self._now_provider = now_provider or _utc_now
        self._sip_minimum_query_delay = sip_minimum_query_delay
        configured_delay = (availability_delay if availability_delay is not None
            else (timedelta(minutes=15) if feed.value == "sip" else timedelta(0)))
        if feed.value == "sip" and configured_delay < sip_minimum_query_delay:
            raise ValueError("SIP availability delay cannot be shorter than Alpaca's 15-minute requirement")
        self._configuration = HistoricalDataConfiguration(
            feed=feed.value,
            adjustment=HISTORICAL_PRICE_ADJUSTMENT,
            availability_delay_seconds=int(configured_delay.total_seconds()),
        )
        self._calendar = xcals.get_calendar("XNYS")

    def retrieve(
        self,
        symbols: str | Sequence[str],
        start: date,
        end: date,
    ) -> HistoricalBarsResult:
        requested = [symbols] if isinstance(symbols, str) else list(symbols)
        if not requested:
            return HistoricalBarsResult(
                status=RetrievalStatus.FAILURE,
                symbols={},
                issues=("No symbols were requested.",),
                configuration=self._configuration,
            )
        if not isinstance(start, date) or isinstance(start, datetime) or not isinstance(end, date) or isinstance(end, datetime):
            raise ValueError("start and end must be calendar dates, not datetimes")
        if start > end:
            raise ValueError("start must be on or before end")

        normalized: list[str] = []
        seen_symbols: set[str] = set()
        failures: dict[str, SymbolBarsResult] = {}
        for value in requested:
            if not isinstance(value, str):
                raise TypeError("Every requested symbol must be a string")
            symbol = value.strip().upper()
            if symbol in seen_symbols or symbol in failures:
                continue
            if not SYMBOL_PATTERN.fullmatch(symbol):
                failures[symbol or repr(value)] = SymbolBarsResult(
                    symbol=symbol or repr(value),
                    status=RetrievalStatus.FAILURE,
                    issues=("Invalid stock symbol format.",),
                    coverage_notes=(
                        "Historical completeness could not be assessed because the symbol format is invalid.",
                    ),
                )
                continue
            normalized.append(symbol)
            seen_symbols.add(symbol)

        request_start = _date_boundary(start)
        request_end = _date_boundary(end, end_exclusive=True)
        now = self._now_provider()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("historical retrieval clock must return a timezone-aware timestamp")
        now = now.astimezone(UTC)
        if self._feed.value == "sip":
            permitted_end = now - self._sip_minimum_query_delay
            # Date-only ranges use an exclusive midnight boundary. For the current
            # session, clamp it to a timestamp that is already 15 minutes historical.
            request_end = min(request_end, permitted_end)
        if request_start >= request_end:
            raise ValueError("requested SIP range does not contain data at least 15 minutes old")

        if normalized:
            expected_sessions = self._expected_sessions(start, end, now=now)
            fetched = self._fetch_symbols(normalized, request_start, request_end)
            for symbol in normalized:
                failures[symbol] = self._validate_symbol(
                    symbol, fetched.get(symbol, ()), expected_sessions
                )

        result_symbols = failures
        if any(result.bars for result in result_symbols.values()):
            status = (
                RetrievalStatus.SUCCESS
                if all(result.status is RetrievalStatus.SUCCESS for result in result_symbols.values())
                else RetrievalStatus.PARTIAL
            )
        else:
            status = RetrievalStatus.FAILURE

        return HistoricalBarsResult(
            status=status,
            symbols=result_symbols,
            configuration=self._configuration,
            request_end_at=request_end,
            retrieved_at=now,
        )

    def _expected_sessions(self, start: date, end: date, *, now: datetime | None = None) -> set[date]:
        return completed_trading_sessions(
            start,
            end,
            now=now or self._now_provider(),
            calendar=self._calendar,
        )

    def _fetch_symbols(
        self,
        symbols: list[str],
        start: datetime,
        end: datetime,
    ) -> dict[str, list[object]]:
        bars_by_symbol: dict[str, list[object]] = {symbol: [] for symbol in symbols}
        for offset in range(0, len(symbols), self._batch_size):
            batch = symbols[offset : offset + self._batch_size]
            request = StockBarsRequest(
                symbol_or_symbols=batch,
                timeframe=TimeFrame.Day,
                start=start,
                end=end,
                feed=self._feed,
                adjustment=Adjustment(HISTORICAL_PRICE_ADJUSTMENT),
            )
            try:
                self._rate_limiter.wait()
                response = self._client.get_stock_bars(request)
            except APIError as exc:
                if exc.status_code in (401, 403, 429):
                    reason = (
                        "Alpaca rate limit reached."
                        if exc.status_code == 429
                        else "Alpaca rejected the historical-data request."
                    )
                    logger.warning(
                        "Alpaca historical-data request failed for a batch (%s symbols, HTTP %s)",
                        len(batch),
                        exc.status_code,
                    )
                    for symbol in batch:
                        bars_by_symbol[symbol] = [_FetchFailure(reason)]
                    if exc.status_code in (401, 403, 429):
                        remaining_reason = (
                            "Request not attempted because an earlier batch was rate-limited."
                            if exc.status_code == 429
                            else "Request not attempted because an earlier batch was rejected."
                        )
                        for symbol in symbols[offset + len(batch) :]:
                            bars_by_symbol[symbol] = [_FetchFailure(remaining_reason)]
                        break
                    continue

                logger.warning(
                    "Alpaca historical-data batch failed (%s symbols); retrying symbols individually",
                    len(batch),
                )
                self._fetch_individually(batch, start, end, bars_by_symbol)
                continue
            except Exception:
                logger.error(
                    "Alpaca historical-data connection failed for a batch (%s symbols)",
                    len(batch),
                )
                for symbol in batch:
                    bars_by_symbol[symbol] = [_FetchFailure("Historical-data connection failed.")]
                continue

            data = response.data if hasattr(response, "data") else response
            if not isinstance(data, Mapping):
                logger.error("Alpaca returned an unexpected historical-data response")
                for symbol in batch:
                    bars_by_symbol[symbol] = [_FetchFailure("Unexpected Alpaca response format.")]
                continue
            for symbol in batch:
                bars_by_symbol[symbol] = list(data.get(symbol) or ())
        return bars_by_symbol

    def _fetch_individually(
        self,
        symbols: list[str],
        start: datetime,
        end: datetime,
        output: dict[str, list[object]],
    ) -> None:
        for symbol in symbols:
            request = StockBarsRequest(
                symbol_or_symbols=symbol,
                timeframe=TimeFrame.Day,
                start=start,
                end=end,
                feed=self._feed,
                adjustment=Adjustment(HISTORICAL_PRICE_ADJUSTMENT),
            )
            try:
                response = self._client.get_stock_bars(request)
            except APIError as exc:
                reason = "Alpaca rate limit reached." if exc.status_code == 429 else "Alpaca API request failed."
                logger.warning("Alpaca historical-data request failed for one symbol (HTTP %s)", exc.status_code)
                output[symbol] = [_FetchFailure(reason)]
                continue
            except Exception:
                logger.error("Alpaca historical-data connection failed for one symbol")
                output[symbol] = [_FetchFailure("Historical-data connection failed.")]
                continue
            data = response.data if hasattr(response, "data") else response
            if not isinstance(data, Mapping):
                output[symbol] = [_FetchFailure("Unexpected Alpaca response format.")]
                continue
            output[symbol] = list(data.get(symbol) or ())

    def _validate_symbol(
        self,
        symbol: str,
        raw_bars: Sequence[object],
        expected_sessions: set[date],
    ) -> SymbolBarsResult:
        issues: list[str] = []
        if raw_bars and isinstance(raw_bars[0], _FetchFailure):
            return SymbolBarsResult(
                symbol=symbol,
                status=RetrievalStatus.FAILURE,
                issues=(raw_bars[0].reason,),
                unverified_sessions=tuple(sorted(expected_sessions)),
                completeness_established=False,
                coverage_notes=(
                    "Historical completeness could not be assessed because retrieval failed.",
                ),
            )
        if not raw_bars:
            return SymbolBarsResult(
                symbol=symbol,
                status=RetrievalStatus.FAILURE,
                issues=("No historical bars returned for the requested period.",),
                unverified_sessions=tuple(sorted(expected_sessions)),
                completeness_established=False,
                coverage_notes=(
                    "Historical completeness is unverified: no bars were returned, and "
                    "no listing-history source is configured to distinguish pre-listing "
                    "or inactive dates from missing vendor data.",
                ),
            )

        validated: list[DailyBar] = []
        seen_timestamps: set[datetime] = set()
        for raw in raw_bars:
            try:
                timestamp = raw.timestamp
                if not isinstance(timestamp, datetime):
                    raise ValueError("timestamp is not a datetime")
                if timestamp.tzinfo is None:
                    raise ValueError("timestamp has no timezone")
                timestamp = timestamp.astimezone(UTC)
                session_date = timestamp.date()
                if session_date not in expected_sessions:
                    issues.append(
                        f"Bar outside the requested completed trading sessions skipped: "
                        f"{timestamp.isoformat()}."
                    )
                    continue
                if timestamp in seen_timestamps:
                    issues.append(f"Duplicate bar timestamp: {timestamp.isoformat()}.")
                    continue
                seen_timestamps.add(timestamp)

                values = {
                    name: float(getattr(raw, name))
                    for name in ("open", "high", "low", "close", "volume")
                }
                if any(not math.isfinite(value) for value in values.values()):
                    raise ValueError("OHLCV contains a non-finite value")
                if any(values[name] <= 0 for name in ("open", "high", "low", "close")):
                    raise ValueError("OHLC prices must be positive")
                if values["volume"] < 0:
                    raise ValueError("volume must not be negative")
                if (
                    values["high"] < max(values["open"], values["close"], values["low"])
                    or values["low"] > min(values["open"], values["close"], values["high"])
                ):
                    raise ValueError("high/low values are inconsistent with OHLC")

                vwap = getattr(raw, "vwap", None)
                if vwap is not None:
                    vwap = float(vwap)
                    if not math.isfinite(vwap) or vwap <= 0:
                        issues.append(f"Invalid VWAP at {timestamp.isoformat()}; omitted.")
                        vwap = None
                trade_count = getattr(raw, "trade_count", None)
                if trade_count is not None:
                    trade_count = float(trade_count)
                    if (
                        not math.isfinite(trade_count)
                        or trade_count < 0
                        or not trade_count.is_integer()
                    ):
                        issues.append(f"Invalid trade count at {timestamp.isoformat()}; omitted.")
                        trade_count = None

                validated.append(
                    DailyBar(
                        symbol=symbol,
                        timestamp=timestamp,
                        open=values["open"],
                        high=values["high"],
                        low=values["low"],
                        close=values["close"],
                        volume=values["volume"],
                        vwap=vwap,
                        trade_count=int(trade_count) if trade_count is not None else None,
                    )
                )
            except (AttributeError, TypeError, ValueError, OverflowError) as exc:
                issues.append(f"Invalid bar skipped: {exc}.")

        validated.sort(key=lambda bar: bar.timestamp)
        if validated:
            first_session = validated[0].timestamp.date()
            last_session = validated[-1].timestamp.date()
            returned_sessions = {bar.timestamp.date() for bar in validated}
            leading_sessions = tuple(
                sorted(session for session in expected_sessions if session < first_session)
            )
            trailing_sessions = tuple(
                sorted(session for session in expected_sessions if session > last_session)
            )
            missing_sessions = tuple(
                sorted(
                    session
                    for session in expected_sessions - returned_sessions
                    if first_session < session < last_session
                )
            )
        else:
            leading_sessions = ()
            trailing_sessions = ()
            unverified_sessions = tuple(sorted(expected_sessions))
            missing_sessions = ()
        if validated:
            unverified_sessions = ()
        coverage_notes = [
            "Historical completeness is unverified because no reliable listing-history "
            "source is configured."
        ]
        if leading_sessions:
            coverage_notes.append(
                "Requested sessions before the first returned bar are unverified, not "
                "classified as missing."
            )
        if trailing_sessions:
            coverage_notes.append(
                "Requested sessions after the last returned bar are unverified, not "
                "classified as missing."
            )
        if not validated:
            coverage_notes.append(
                "No valid bars remain, so requested-session coverage cannot be assessed."
            )
        if missing_sessions:
            issues.append(f"Missing bars for {len(missing_sessions)} expected trading session(s).")

        if not validated:
            status = RetrievalStatus.FAILURE
        elif issues:
            status = RetrievalStatus.PARTIAL
        else:
            status = RetrievalStatus.SUCCESS
        return SymbolBarsResult(
            symbol=symbol,
            status=status,
            bars=tuple(validated),
            issues=tuple(issues),
            missing_sessions=missing_sessions,
            unverified_leading_sessions=leading_sessions,
            unverified_trailing_sessions=trailing_sessions,
            unverified_sessions=unverified_sessions,
            completeness_established=False,
            coverage_notes=tuple(coverage_notes),
        )


@dataclass(frozen=True)
class _FetchFailure:
    reason: str
