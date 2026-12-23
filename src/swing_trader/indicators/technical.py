from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import math
import re
from typing import Callable, Mapping, Sequence
from zoneinfo import ZoneInfo

from swing_trader.config import HISTORICAL_PRICE_ADJUSTMENT
from swing_trader.data.historical_bars import (
    DailyBar,
    completed_trading_sessions,
)
from swing_trader.storage.repository import (
    CoverageRecord,
    HistoricalCandleRepository,
)


UTC = timezone.utc
NEW_YORK = ZoneInfo("America/New_York")
SYMBOL_PATTERN = re.compile(r"^[A-Z][A-Z0-9]*(?:[.-][A-Z0-9]+)*$")
SMA_PERIODS = (10, 20, 50, 150, 200)
RETURN_PERIODS = {"3m": 63, "6m": 126, "12m": 252}
RELATIVE_WEIGHTS = {"3m": 0.5, "6m": 0.3, "12m": 0.2}
LOOKBACK_CALENDAR_DAYS = 400


@dataclass(frozen=True)
class IndicatorValue:
    value: float | None
    reason: str | None = None
    observations: int = 0

    @property
    def available(self) -> bool:
        return self.value is not None


@dataclass(frozen=True)
class RelativePeriodPerformance:
    stock_return_pct: IndicatorValue
    benchmark_return_pct: IndicatorValue
    excess_return_pct: IndicatorValue


@dataclass(frozen=True)
class RelativePerformance:
    periods: Mapping[str, RelativePeriodPerformance]
    weighted_excess_return_pct: IndicatorValue


@dataclass(frozen=True)
class IndicatorDataQuality:
    missing_sessions: tuple[date, ...]
    unverified_leading_sessions: tuple[date, ...]
    unverified_trailing_sessions: tuple[date, ...]
    unverified_sessions: tuple[date, ...]
    validation_issues: tuple[str, ...]
    coverage_notes: tuple[str, ...]
    completeness_established: bool


@dataclass(frozen=True)
class TechnicalIndicatorSnapshot:
    symbol: str
    as_of: date | None
    sma: Mapping[int, IndicatorValue]
    sma_200_20_sessions_ago: IndicatorValue
    high_52_week: IndicatorValue
    low_52_week: IndicatorValue
    distance_from_52_week_high_pct: IndicatorValue
    distance_from_52_week_low_pct: IndicatorValue
    daily_return_pct: IndicatorValue
    return_3m_pct: IndicatorValue
    return_6m_pct: IndicatorValue
    return_12m_pct: IndicatorValue
    atr_14: IndicatorValue
    average_daily_volume_50: IndicatorValue
    average_daily_dollar_volume_50: IndicatorValue
    relative_performance: RelativePerformance
    data_quality: IndicatorDataQuality
    price_basis: str = "split_adjusted"


@dataclass(frozen=True)
class IndicatorBatchResult:
    as_of: date
    benchmark_symbol: str
    results: Mapping[str, TechnicalIndicatorSnapshot]
    issues: tuple[str, ...] = ()


class IndicatorConfigurationError(RuntimeError):
    """The stored historical-data adjustment basis is unknown or unsupported."""


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _unavailable(reason: str, observations: int = 0) -> IndicatorValue:
    return IndicatorValue(value=None, reason=reason, observations=observations)


class TechnicalIndicatorEngine:
    """Calculate daily indicators from a historical-candle repository."""

    def __init__(
        self,
        repository: HistoricalCandleRepository,
        benchmark_symbol: str = "SPY",
        now_provider: Callable[[], datetime] = _now_utc,
    ) -> None:
        self._repository = repository
        self.benchmark_symbol = self._normalize_symbol(benchmark_symbol)
        self._now_provider = now_provider

    def calculate(
        self,
        symbols: str | Sequence[str],
        *,
        as_of: date | None = None,
        availability_as_of: datetime | None = None,
    ) -> IndicatorBatchResult:
        now = self._now_provider()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now_provider must return a timezone-aware datetime")
        today = now.astimezone(NEW_YORK).date()
        requested_as_of = today if as_of is None else self._validate_date(as_of)
        if requested_as_of > today:
            raise ValueError("as_of must not be in the future")
        if availability_as_of is not None and (
            availability_as_of.tzinfo is None
            or availability_as_of.utcoffset() is None
        ):
            raise ValueError("availability_as_of must be timezone-aware")
        data_cutoff = (
            availability_as_of.astimezone(UTC)
            if availability_as_of is not None
            else None
        )

        requested_symbols = [symbols] if isinstance(symbols, str) else list(symbols)
        normalized_symbols = tuple(
            dict.fromkeys(self._normalize_symbol(symbol) for symbol in requested_symbols)
        )
        if not normalized_symbols:
            return IndicatorBatchResult(
                as_of=requested_as_of,
                benchmark_symbol=self.benchmark_symbol,
                results={},
                issues=("No symbols were requested.",),
            )

        dataset_metadata = self._repository.get_dataset_metadata()
        if dataset_metadata is None:
            raise IndicatorConfigurationError(
                "Historical dataset adjustment metadata is unknown; "
                "split-adjusted indicators cannot be calculated."
            )
        if dataset_metadata.adjustment != HISTORICAL_PRICE_ADJUSTMENT:
            raise IndicatorConfigurationError(
                "Technical indicators require split-adjusted historical candles."
            )

        lookback_start = requested_as_of - timedelta(days=LOOKBACK_CALENDAR_DAYS)
        expected_sessions = tuple(
            sorted(
                completed_trading_sessions(
                    lookback_start,
                    requested_as_of,
                    now=now,
                )
            )
        )
        requested_data_symbols = tuple(
            dict.fromkeys((*normalized_symbols, self.benchmark_symbol))
        )
        candles = self._repository.get_candles(
            requested_data_symbols,
            start=lookback_start,
            end=requested_as_of,
        )
        bars_by_symbol, ingestion_issues = self._group_completed_bars(
            candles,
            requested_data_symbols,
            expected_sessions,
            requested_as_of,
        )

        results: dict[str, TechnicalIndicatorSnapshot] = {}
        for symbol in normalized_symbols:
            coverage_records = self._repository.get_coverage_records(symbol)
            data_quality = self._data_quality(
                bars_by_symbol[symbol],
                expected_sessions,
                coverage_records,
                lookback_start,
                requested_as_of,
                ingestion_issues.get(symbol, ()),
                data_cutoff,
            )
            results[symbol] = self._calculate_symbol(
                symbol,
                requested_as_of,
                bars_by_symbol[symbol],
                bars_by_symbol[self.benchmark_symbol],
                expected_sessions,
                data_quality,
            )

        return IndicatorBatchResult(
            as_of=requested_as_of,
            benchmark_symbol=self.benchmark_symbol,
            results=results,
        )

    @staticmethod
    def _validate_date(value: date) -> date:
        if not isinstance(value, date) or isinstance(value, datetime):
            raise ValueError("as_of must be a calendar date, not a datetime")
        return value

    @staticmethod
    def _normalize_symbol(symbol: str) -> str:
        if not isinstance(symbol, str):
            raise TypeError("Every symbol must be a string")
        normalized = symbol.strip().upper()
        if not SYMBOL_PATTERN.fullmatch(normalized):
            raise ValueError("Invalid symbol format")
        return normalized

    @staticmethod
    def _group_completed_bars(
        candles: Sequence[DailyBar],
        symbols: Sequence[str],
        expected_sessions: Sequence[date],
        as_of: date,
    ) -> tuple[dict[str, dict[date, DailyBar]], dict[str, tuple[str, ...]]]:
        expected = set(expected_sessions)
        bars: dict[str, dict[date, DailyBar]] = {symbol: {} for symbol in symbols}
        issues: dict[str, list[str]] = {symbol: [] for symbol in symbols}
        invalid_dates: dict[str, set[date]] = {symbol: set() for symbol in symbols}
        for candle in candles:
            if not isinstance(candle.symbol, str):
                continue
            symbol = candle.symbol.strip().upper()
            if symbol not in bars:
                continue
            timestamp = candle.timestamp
            if (
                not isinstance(timestamp, datetime)
                or timestamp.tzinfo is None
                or timestamp.utcoffset() is None
            ):
                issues[symbol].append("Skipped a candle with a timezone-naive timestamp.")
                continue
            session_date = timestamp.astimezone(UTC).date()
            if session_date > as_of:
                issues[symbol].append("Ignored a future candle beyond the requested as_of date.")
                continue
            if session_date not in expected:
                issues[symbol].append(
                    "Ignored a candle outside completed XNYS sessions, including any "
                    "unfinished current-day candle."
                )
                continue
            if not TechnicalIndicatorEngine._valid_ohlcv(candle):
                issues[symbol].append(
                    f"Skipped invalid OHLCV observations for {session_date.isoformat()}."
                )
                invalid_dates[symbol].add(session_date)
                bars[symbol].pop(session_date, None)
                continue
            if session_date in bars[symbol]:
                issues[symbol].append(
                    f"Skipped duplicate stored observations for {session_date.isoformat()}."
                )
                invalid_dates[symbol].add(session_date)
                bars[symbol].pop(session_date, None)
                continue
            if session_date not in invalid_dates[symbol]:
                bars[symbol][session_date] = candle

        return (
            bars,
            {symbol: tuple(messages) for symbol, messages in issues.items()},
        )

    @staticmethod
    def _valid_ohlcv(candle: DailyBar) -> bool:
        try:
            open_price, high, low, close, volume = (
                float(value)
                for value in (
                    candle.open,
                    candle.high,
                    candle.low,
                    candle.close,
                    candle.volume,
                )
            )
        except (TypeError, ValueError, OverflowError):
            return False
        if any(
            not math.isfinite(value)
            for value in (open_price, high, low, close, volume)
        ):
            return False
        return (
            open_price > 0
            and high > 0
            and low > 0
            and close > 0
            and volume >= 0
            and high >= max(open_price, low, close)
            and low <= min(open_price, high, close)
        )

    @staticmethod
    def _data_quality(
        bars: Mapping[date, DailyBar],
        expected_sessions: Sequence[date],
        coverage_records: Sequence[CoverageRecord],
        lookback_start: date,
        as_of: date,
        ingestion_issues: Sequence[str],
        availability_as_of: datetime | None,
    ) -> IndicatorDataQuality:
        expected = tuple(day for day in expected_sessions if day <= as_of)
        observed = sorted(bars)
        relevant_records = tuple(
            record
            for record in coverage_records
            if record.requested_end >= lookback_start
            and record.requested_start <= as_of
            and (
                availability_as_of is None
                or record.recorded_at <= availability_as_of
            )
        )

        if observed:
            first_observed, last_observed = observed[0], observed[-1]
            leading = {day for day in expected if day < first_observed}
            trailing = {day for day in expected if day > last_observed}
            internal_gaps = {
                day
                for day in expected
                if first_observed < day < last_observed and day not in bars
            }
            unverified_sessions: set[date] = set()
        else:
            leading = set()
            trailing = set()
            internal_gaps = set()
            unverified_sessions = set(expected)

        missing_sessions = set(internal_gaps)
        validation_issues = list(ingestion_issues)
        coverage_notes = [
            "Historical completeness is unverified because no reliable listing-history "
            "source is configured."
        ]
        if not relevant_records:
            coverage_notes.append("No stored Stage 3 coverage record overlaps this calculation window.")
        for record in relevant_records:
            missing_sessions.update(
                day
                for day in record.missing_sessions
                if lookback_start <= day <= as_of
                and day not in bars
                and observed
                and observed[0] < day < observed[-1]
            )
            leading.update(
                day
                for day in record.unverified_leading_sessions
                if lookback_start <= day <= as_of and day not in bars
            )
            trailing.update(
                day
                for day in record.unverified_trailing_sessions
                if lookback_start <= day <= as_of and day not in bars
            )
            unverified_sessions.update(
                day
                for day in record.unverified_sessions
                if lookback_start <= day <= as_of and day not in bars
            )
            validation_issues.extend(record.issues)
            coverage_notes.extend(record.coverage_notes)

        if leading:
            coverage_notes.append(
                "Leading sessions without observations are unverified, not classified as missing."
            )
        if trailing:
            coverage_notes.append(
                "Trailing sessions without observations are unverified, not classified as missing."
            )
        return IndicatorDataQuality(
            missing_sessions=tuple(sorted(missing_sessions)),
            unverified_leading_sessions=tuple(sorted(leading)),
            unverified_trailing_sessions=tuple(sorted(trailing)),
            unverified_sessions=tuple(sorted(unverified_sessions)),
            validation_issues=tuple(dict.fromkeys(validation_issues)),
            coverage_notes=tuple(dict.fromkeys(coverage_notes)),
            completeness_established=False,
        )

    def _calculate_symbol(
        self,
        symbol: str,
        requested_as_of: date,
        bars: Mapping[date, DailyBar],
        benchmark_bars: Mapping[date, DailyBar],
        all_sessions: Sequence[date],
        data_quality: IndicatorDataQuality,
    ) -> TechnicalIndicatorSnapshot:
        available_dates = [day for day in all_sessions if day in bars]
        effective_as_of = available_dates[-1] if available_dates else None
        if effective_as_of is None:
            empty_reason = "No valid completed daily candles are stored for this symbol."
            sma = {period: _unavailable(empty_reason) for period in SMA_PERIODS}
            unavailable = _unavailable(empty_reason)
            relative = self._calculate_relative_performance(
                {}, {}, (), empty_reason
            )
            return TechnicalIndicatorSnapshot(
                symbol=symbol,
                as_of=None,
                sma=sma,
                sma_200_20_sessions_ago=_unavailable(empty_reason),
                high_52_week=unavailable,
                low_52_week=unavailable,
                distance_from_52_week_high_pct=unavailable,
                distance_from_52_week_low_pct=unavailable,
                daily_return_pct=unavailable,
                return_3m_pct=unavailable,
                return_6m_pct=unavailable,
                return_12m_pct=unavailable,
                atr_14=unavailable,
                average_daily_volume_50=unavailable,
                average_daily_dollar_volume_50=unavailable,
                relative_performance=relative,
                data_quality=data_quality,
            )

        sessions = tuple(day for day in all_sessions if day <= effective_as_of)
        sma = {
            period: self._window_average(
                bars, sessions, period, "close", f"SMA-{period}"
            )
            for period in SMA_PERIODS
        }
        sma_200_20_sessions_ago = self._window_average(
            bars,
            sessions[:-20],
            200,
            "close",
            "200-session SMA 20 sessions ago",
        )
        high_52_week = self._window_extreme(
            bars, sessions, 252, "high", "52-week high", max
        )
        low_52_week = self._window_extreme(
            bars, sessions, 252, "low", "52-week low", min
        )
        current_close = bars[effective_as_of].close
        distance_from_high = self._distance(current_close, high_52_week, "high")
        distance_from_low = self._distance(current_close, low_52_week, "low")
        daily_return = self._period_return(bars, sessions, 1, "daily return")
        returns = {
            period: self._period_return(bars, sessions, lookback, f"{period} return")
            for period, lookback in RETURN_PERIODS.items()
        }
        atr_14 = self._average_true_range(bars, sessions, 14)
        average_volume = self._window_average(
            bars, sessions, 50, "volume", "50-session average volume"
        )
        average_dollar_volume = self._average_dollar_volume(bars, sessions, 50)
        relative = self._calculate_relative_performance(
            bars, benchmark_bars, sessions, None
        )

        if effective_as_of < requested_as_of:
            stale_sessions = [
                day for day in all_sessions if effective_as_of < day <= requested_as_of
            ]
            if stale_sessions:
                stale_note = (
                    "Latest stored candle precedes the latest completed session in the "
                    "requested as_of range."
                )
                data_quality = IndicatorDataQuality(
                    missing_sessions=data_quality.missing_sessions,
                    unverified_leading_sessions=data_quality.unverified_leading_sessions,
                    unverified_trailing_sessions=tuple(
                        sorted(set(data_quality.unverified_trailing_sessions) | set(stale_sessions))
                    ),
                    unverified_sessions=data_quality.unverified_sessions,
                    validation_issues=data_quality.validation_issues,
                    coverage_notes=tuple(
                        dict.fromkeys((*data_quality.coverage_notes, stale_note))
                    ),
                    completeness_established=False,
                )

        return TechnicalIndicatorSnapshot(
            symbol=symbol,
            as_of=effective_as_of,
            sma=sma,
            sma_200_20_sessions_ago=sma_200_20_sessions_ago,
            high_52_week=high_52_week,
            low_52_week=low_52_week,
            distance_from_52_week_high_pct=distance_from_high,
            distance_from_52_week_low_pct=distance_from_low,
            daily_return_pct=daily_return,
            return_3m_pct=returns["3m"],
            return_6m_pct=returns["6m"],
            return_12m_pct=returns["12m"],
            atr_14=atr_14,
            average_daily_volume_50=average_volume,
            average_daily_dollar_volume_50=average_dollar_volume,
            relative_performance=relative,
            data_quality=data_quality,
        )

    @staticmethod
    def _window_dates(
        sessions: Sequence[date], period: int, label: str
    ) -> tuple[date, ...] | IndicatorValue:
        if len(sessions) < period:
            return _unavailable(
                f"Insufficient completed sessions for {label}: "
                f"need {period}, have {len(sessions)}.",
                observations=len(sessions),
            )
        return tuple(sessions[-period:])

    def _window_average(
        self,
        bars: Mapping[date, DailyBar],
        sessions: Sequence[date],
        period: int,
        field: str,
        label: str,
    ) -> IndicatorValue:
        window = self._window_dates(sessions, period, label)
        if isinstance(window, IndicatorValue):
            return window
        missing = [day for day in window if day not in bars]
        if missing:
            return _unavailable(
                f"{label} unavailable; missing observations on "
                + ", ".join(day.isoformat() for day in missing),
                observations=period - len(missing),
            )
        return IndicatorValue(
            value=sum(float(getattr(bars[day], field)) for day in window) / period,
            observations=period,
        )

    def _window_extreme(
        self,
        bars: Mapping[date, DailyBar],
        sessions: Sequence[date],
        period: int,
        field: str,
        label: str,
        reducer: Callable[[Sequence[float]], float],
    ) -> IndicatorValue:
        window = self._window_dates(sessions, period, label)
        if isinstance(window, IndicatorValue):
            return window
        missing = [day for day in window if day not in bars]
        if missing:
            return _unavailable(
                f"{label} unavailable; missing observations on "
                + ", ".join(day.isoformat() for day in missing),
                observations=period - len(missing),
            )
        values = [float(getattr(bars[day], field)) for day in window]
        return IndicatorValue(value=reducer(values), observations=period)

    @staticmethod
    def _period_return(
        bars: Mapping[date, DailyBar],
        sessions: Sequence[date],
        periods_back: int,
        label: str,
    ) -> IndicatorValue:
        if len(sessions) <= periods_back:
            return _unavailable(
                f"Insufficient completed sessions for {label}: need "
                f"{periods_back + 1}, have {len(sessions)}.",
                observations=len(sessions),
            )
        start_date = sessions[-(periods_back + 1)]
        end_date = sessions[-1]
        start_bar = bars.get(start_date)
        end_bar = bars.get(end_date)
        if start_bar is None or end_bar is None:
            missing = [
                day.isoformat()
                for day, bar in ((start_date, start_bar), (end_date, end_bar))
                if bar is None
            ]
            return _unavailable(
                f"{label} unavailable; missing endpoint close on " + ", ".join(missing),
                observations=int(start_bar is not None) + int(end_bar is not None),
            )
        return IndicatorValue(
            value=(end_bar.close / start_bar.close - 1.0) * 100.0,
            observations=2,
        )

    @staticmethod
    def _distance(
        close: float,
        extreme: IndicatorValue,
        label: str,
    ) -> IndicatorValue:
        if extreme.value is None:
            return _unavailable(
                f"Distance from 52-week {label} unavailable: {extreme.reason}",
                observations=extreme.observations,
            )
        return IndicatorValue(
            value=(close / extreme.value - 1.0) * 100.0,
            observations=extreme.observations,
        )

    @staticmethod
    def _average_true_range(
        bars: Mapping[date, DailyBar],
        sessions: Sequence[date],
        period: int,
    ) -> IndicatorValue:
        required_sessions = period + 1
        window = TechnicalIndicatorEngine._window_dates(
            sessions, required_sessions, f"ATR-{period}"
        )
        if isinstance(window, IndicatorValue):
            return window
        missing = [day for day in window if day not in bars]
        if missing:
            return _unavailable(
                f"ATR-{period} unavailable; missing observations on "
                + ", ".join(day.isoformat() for day in missing),
                observations=required_sessions - len(missing),
            )
        true_ranges = []
        for previous_day, day in zip(window, window[1:]):
            bar = bars[day]
            previous_close = bars[previous_day].close
            true_ranges.append(
                max(
                    bar.high - bar.low,
                    abs(bar.high - previous_close),
                    abs(bar.low - previous_close),
                )
            )
        return IndicatorValue(
            value=sum(true_ranges) / period,
            observations=period,
        )

    @staticmethod
    def _average_dollar_volume(
        bars: Mapping[date, DailyBar],
        sessions: Sequence[date],
        period: int,
    ) -> IndicatorValue:
        label = f"{period}-session average dollar volume"
        window = TechnicalIndicatorEngine._window_dates(sessions, period, label)
        if isinstance(window, IndicatorValue):
            return window
        missing = [day for day in window if day not in bars]
        if missing:
            return _unavailable(
                f"{label} unavailable; missing observations on "
                + ", ".join(day.isoformat() for day in missing),
                observations=period - len(missing),
            )
        return IndicatorValue(
            value=sum(bars[day].close * bars[day].volume for day in window) / period,
            observations=period,
        )

    @staticmethod
    def _calculate_relative_performance(
        stock_bars: Mapping[date, DailyBar],
        benchmark_bars: Mapping[date, DailyBar],
        sessions: Sequence[date],
        empty_reason: str | None,
    ) -> RelativePerformance:
        periods: dict[str, RelativePeriodPerformance] = {}
        weighted_values: list[float] = []
        for period, periods_back in RETURN_PERIODS.items():
            if empty_reason is not None:
                stock_return = _unavailable(empty_reason)
                benchmark_return = _unavailable(empty_reason)
            elif len(sessions) <= periods_back:
                reason = (
                    f"Insufficient completed sessions for {period} relative performance: "
                    f"need {periods_back + 1}, have {len(sessions)}."
                )
                stock_return = _unavailable(reason, len(sessions))
                benchmark_return = _unavailable(reason, len(sessions))
            else:
                start_date = sessions[-(periods_back + 1)]
                end_date = sessions[-1]
                stock_return = TechnicalIndicatorEngine._return_for_dates(
                    stock_bars, start_date, end_date, f"{period} stock return"
                )
                benchmark_return = TechnicalIndicatorEngine._return_for_dates(
                    benchmark_bars,
                    start_date,
                    end_date,
                    f"{period} benchmark return",
                )
            if stock_return.value is None or benchmark_return.value is None:
                excess = _unavailable(
                    stock_return.reason or benchmark_return.reason or "Relative return unavailable.",
                    min(stock_return.observations, benchmark_return.observations),
                )
            else:
                excess = IndicatorValue(
                    stock_return.value - benchmark_return.value,
                    observations=2,
                )
                weighted_values.append(excess.value)
            periods[period] = RelativePeriodPerformance(
                stock_return_pct=stock_return,
                benchmark_return_pct=benchmark_return,
                excess_return_pct=excess,
            )

        if len(weighted_values) != len(RELATIVE_WEIGHTS):
            weighted = _unavailable(
                "Weighted relative performance unavailable until all three horizons "
                "have aligned stock and benchmark returns."
            )
        else:
            weighted = IndicatorValue(
                value=sum(
                    periods[period].excess_return_pct.value * weight
                    for period, weight in RELATIVE_WEIGHTS.items()
                ),
                observations=len(RELATIVE_WEIGHTS),
            )
        return RelativePerformance(periods=periods, weighted_excess_return_pct=weighted)

    @staticmethod
    def _return_for_dates(
        bars: Mapping[date, DailyBar],
        start_date: date,
        end_date: date,
        label: str,
    ) -> IndicatorValue:
        start_bar = bars.get(start_date)
        end_bar = bars.get(end_date)
        if start_bar is None or end_bar is None:
            missing = [
                day.isoformat()
                for day, bar in ((start_date, start_bar), (end_date, end_bar))
                if bar is None
            ]
            return _unavailable(
                f"{label} unavailable; missing aligned endpoint close on "
                + ", ".join(missing),
                observations=int(start_bar is not None) + int(end_bar is not None),
            )
        return IndicatorValue(
            value=(end_bar.close / start_bar.close - 1.0) * 100.0,
            observations=2,
        )
