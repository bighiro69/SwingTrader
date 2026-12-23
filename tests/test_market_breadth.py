from datetime import date, datetime, timedelta, timezone

from swing_trader.analysis.breadth import UniverseMembershipSnapshot, calculate_market_breadth
from swing_trader.data.historical_bars import DailyBar

UTC = timezone.utc
DAY = date(2026, 12, 22)
AT = datetime(2026, 12, 22, 21, tzinfo=UTC)


def bars(symbol, count=50):
    return tuple(DailyBar(symbol, datetime.combine(DAY - timedelta(days=49 - i), datetime.min.time(), UTC),
        10, 11, 9, 10 + i / 100, 100) for i in range(count))


def test_breadth_calculates_over_entire_complete_membership():
    membership = UniverseMembershipSnapshot(DAY, ("AAA", "BBB"), "fixture", "universe-1", AT, True)
    result = calculate_market_breadth(membership, (*bars("AAA"), *bars("BBB")), session_close=AT)
    assert result.complete and result.covered_count == 2
    assert result.observation is not None and result.observation.percent_above_50_day == 100


def test_breadth_is_indeterminate_when_any_member_is_missing():
    membership = UniverseMembershipSnapshot(DAY, ("AAA", "BBB"), "fixture", "universe-1", AT, True)
    result = calculate_market_breadth(membership, bars("AAA"), session_close=AT)
    assert not result.complete and result.observation is None
    assert result.missing_symbols == ("BBB",)

