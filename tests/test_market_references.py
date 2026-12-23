from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from swing_trader.analysis.market_references import summarize_market_references
from swing_trader.data.historical_bars import DailyBar

UTC = timezone.utc


def _bars():
    start = date(2024, 1, 2)
    symbols = ("SPY", "IWM", "RSP", "XLK", "XLF")
    rows = []
    index, day = 0, start
    while index < 260:
        if day.weekday() >= 5:
            day += timedelta(days=1)
            continue
        for offset, symbol in enumerate(symbols):
            close = 100 + index * (0.20 if symbol == "XLK" else 0.08 + offset * 0.01)
            rows.append(DailyBar(symbol, datetime.combine(day, datetime.min.time(), UTC),
                close, close + 1, close - 1, close, 1_000_000))
        index += 1
        day += timedelta(days=1)
    return rows


def test_sip_reference_report_measures_rotation_participation_and_divergence_without_scoring():
    bars = _bars()
    as_of = max(item.timestamp.date() for item in bars)
    report = summarize_market_references(bars, as_of=as_of, feed="sip", sector_symbols=("XLK", "XLF"))
    assert report.scoring_points == 0 and report.mandatory_gates_added == 0
    assert report.benchmark_above_sma50 is True
    assert report.participation["reference_etfs_above_sma50"].participation_pct is not None
    assert report.participation["reference_etfs_above_sma50"].contributing_symbols
    assert report.spy_realized_volatility_20d_annualized_pct is not None
    assert report.spy_volatility_returns == 20
    assert report.sector_rotation_63d and report.sector_rotation_63d[0][0] == "XLK"
    assert report.agreement in {"AGREES_WITH_SPY", "DIVERGES_FROM_SPY"}


def test_non_sip_market_reference_inputs_are_indeterminate():
    report = summarize_market_references(_bars(), as_of=date(2024, 9, 17), feed="iex", sector_symbols=("XLK",))
    assert report.agreement.startswith("INDETERMINATE")
    assert report.observations == ()
    assert report.scoring_points == 0 and report.mandatory_gates_added == 0


def test_watchlist_participation_uses_only_explicit_eligible_symbols_and_reports_coverage():
    bars = _bars()
    as_of = max(item.timestamp.date() for item in bars)
    report = summarize_market_references(bars, as_of=as_of, feed="sip",
        sector_symbols=("XLK",), eligible_watchlist_symbols=("XLK", "XLF", "MISSING"))
    metric = report.participation["eligible_watchlist_above_sma50"]
    assert metric.eligible_denominator == 3
    assert metric.covered_members == 2
    assert metric.unavailable_symbols == ("MISSING",)
    assert set(metric.contributing_symbols) == {"XLK", "XLF"}
    assert set(metric.above_symbols) <= set(metric.contributing_symbols)
    assert "not complete market breadth" in metric.population
