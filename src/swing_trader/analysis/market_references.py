"""Observation-only market references from a single consolidated candle feed."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from math import sqrt
from typing import Mapping, Sequence

from swing_trader.data.historical_bars import DailyBar

DEFAULT_SECTOR_ETFS = ("XLB", "XLC", "XLE", "XLF", "XLI", "XLK", "XLP", "XLRE", "XLU", "XLV", "XLY")


@dataclass(frozen=True)
class ReferenceObservation:
    symbol: str
    as_of: str | None
    relative_strength_63d_pct: Decimal | None
    relative_strength_126d_pct: Decimal | None
    relative_strength_252d_pct: Decimal | None
    above_sma50: bool | None
    above_sma200: bool | None
    sma50_trend: str
    data_status: str


@dataclass(frozen=True)
class ParticipationMetric:
    label: str
    eligible_denominator: int
    covered_members: int
    coverage_pct: Decimal | None
    above_count: int
    participation_pct: Decimal | None
    contributing_symbols: tuple[str, ...]
    above_symbols: tuple[str, ...]
    unavailable_symbols: tuple[str, ...]
    population: str


@dataclass(frozen=True)
class MarketReferenceReport:
    feed: str
    benchmark: str
    observations: tuple[ReferenceObservation, ...]
    participation: Mapping[str, ParticipationMetric]
    sector_rotation_63d: tuple[tuple[str, Decimal], ...]
    agreement: str
    benchmark_above_sma50: bool | None = None
    spy_realized_volatility_20d_annualized_pct: Decimal | None = None
    spy_volatility_returns: int = 0
    spy_volatility_as_of: str | None = None
    scoring_points: int = 0
    mandatory_gates_added: int = 0
    explanation: str = "Observation only; not used in technical scoring or trade authorization."


def summarize_market_references(candles: Sequence[DailyBar], *, as_of,
                                feed: str, sector_symbols: Sequence[str] = DEFAULT_SECTOR_ETFS,
                                benchmark: str = "SPY",
                                eligible_watchlist_symbols: Sequence[str] = ()) -> MarketReferenceReport:
    """Measure references, watchlist-only participation, and realized SPY volatility.

    Participation uses only the caller's verified current eligible universe. It is
    explicitly not complete market breadth. Reference ETF participation is reported
    separately and names its full denominator. All calculations require SIP bars.
    """
    if feed.lower() != "sip":
        return MarketReferenceReport(feed, benchmark, (), {
            "reference_etfs_above_sma50": _empty_metric("IWM/RSP reference ETFs"),
            "reference_etfs_above_sma200": _empty_metric("IWM/RSP reference ETFs"),
            "eligible_watchlist_above_sma50": _empty_metric("verified eligible watchlist; not market breadth"),
            "eligible_watchlist_above_sma200": _empty_metric("verified eligible watchlist; not market breadth"),
        }, (), "INDETERMINATE: consolidated SIP feed required")

    grouped: dict[str, dict] = {}
    for bar in candles:
        day = bar.timestamp.date()
        if day <= as_of:
            grouped.setdefault(bar.symbol.upper(), {})[day] = Decimal(str(bar.close))
    members = tuple(dict.fromkeys(("IWM", "RSP", *[item.strip().upper() for item in sector_symbols])))
    benchmark_days = sorted(grouped.get(benchmark.upper(), {}))
    benchmark_rows = [(day, grouped[benchmark.upper()][day]) for day in benchmark_days]
    by_symbol: dict[str, ReferenceObservation] = {}
    for symbol in members:
        rows = [(day, grouped.get(symbol, {}).get(day)) for day, _ in benchmark_rows]
        if len(rows) < 253 or rows[-1][0] != as_of or any(value is None for _, value in rows):
            by_symbol[symbol] = ReferenceObservation(symbol, rows[-1][0].isoformat() if rows else None,
                None, None, None, None, None, "UNKNOWN", "INSUFFICIENT_OR_UNALIGNED_SIP_HISTORY")
            continue
        closes = [value for _, value in rows]
        bclose = [value for _, value in benchmark_rows]
        excess = {horizon: ((closes[-1] / closes[-1-horizon] - 1)
            - (bclose[-1] / bclose[-1-horizon] - 1)) * 100 for horizon in (63, 126, 252)}
        sma50, sma200 = sum(closes[-50:]) / 50, sum(closes[-200:]) / 200
        prior50 = sum(closes[-60:-10]) / 50
        by_symbol[symbol] = ReferenceObservation(symbol, rows[-1][0].isoformat(), excess[63],
            excess[126], excess[252], closes[-1] > sma50, closes[-1] > sma200,
            "RISING" if sma50 > prior50 else "FALLING_OR_FLAT", "COMPLETE_ALIGNED_SIP_HISTORY")

    broad = [by_symbol[s] for s in ("IWM", "RSP")]
    sector = [by_symbol[s] for s in members if s not in {"IWM", "RSP"}]
    participation = {
        "reference_etfs_above_sma50": _reference_metric(broad, "above_sma50", "IWM/RSP reference ETFs"),
        "reference_etfs_above_sma200": _reference_metric(broad, "above_sma200", "IWM/RSP reference ETFs"),
        "eligible_watchlist_above_sma50": _watchlist_metric(grouped, eligible_watchlist_symbols, as_of, 50),
        "eligible_watchlist_above_sma200": _watchlist_metric(grouped, eligible_watchlist_symbols, as_of, 200),
    }
    ranked = tuple(sorted(((item.symbol, item.relative_strength_63d_pct) for item in sector
        if item.relative_strength_63d_pct is not None), key=lambda row: row[1], reverse=True))
    benchmark_above = None
    if len(benchmark_rows) >= 50 and benchmark_rows[-1][0] == as_of:
        benchmark_above = benchmark_rows[-1][1] > sum((v for _, v in benchmark_rows[-50:]), Decimal("0")) / 50
    broad_covered = all(item.above_sma50 is not None for item in broad)
    agreement = ("AGREES_WITH_SPY" if broad_covered and benchmark_above is not None
        and all(item.above_sma50 == benchmark_above for item in broad)
        else "DIVERGES_FROM_SPY" if broad_covered and benchmark_above is not None else "INDETERMINATE")
    if not sector or any(item.relative_strength_63d_pct is None for item in sector):
        agreement += "; SECTOR_ROTATION_INCOMPLETE"
    spy_vol, return_count, vol_day = _realized_volatility_20d(grouped.get(benchmark.upper(), {}), as_of)
    return MarketReferenceReport(feed.lower(), benchmark.upper(), tuple(by_symbol[s] for s in members),
        participation, ranked, agreement, benchmark_above, spy_vol, return_count, vol_day)


def _empty_metric(population: str) -> ParticipationMetric:
    return ParticipationMetric("", 0, 0, None, 0, None, (), (), (), population)


def _reference_metric(observations, field: str, population: str) -> ParticipationMetric:
    covered = [item for item in observations if getattr(item, field) is not None]
    denominator = len(observations)
    above = tuple(item.symbol for item in covered if getattr(item, field))
    return ParticipationMetric(f"IWM/RSP reference ETFs above SMA{50 if field.endswith('sma50') else 200}", denominator, len(covered),
        Decimal(len(covered) * 100) / denominator if denominator else None,
        len(above), Decimal(len(above) * 100) / len(covered) if covered else None,
        tuple(item.symbol for item in covered), above,
        tuple(item.symbol for item in observations if getattr(item, field) is None), population)


def _watchlist_metric(grouped, symbols, as_of, window) -> ParticipationMetric:
    universe = tuple(dict.fromkeys(item.strip().upper() for item in symbols))
    field = f"close_above_sma{window}"
    contributors, above_symbols, unavailable = [], [], []
    for symbol in universe:
        rows = sorted((day, value) for day, value in grouped.get(symbol, {}).items() if day <= as_of)
        if len(rows) < window or rows[-1][0] != as_of:
            unavailable.append(symbol)
            continue
        close = rows[-1][1]
        average = sum((value for _, value in rows[-window:]), Decimal("0")) / window
        contributors.append(symbol)
        if close > average:
            above_symbols.append(symbol)
    covered = len(contributors)
    return ParticipationMetric(f"Verified eligible watchlist above SMA{window}", len(universe), covered,
        Decimal(covered * 100) / len(universe) if universe else None,
        len(above_symbols), Decimal(len(above_symbols) * 100) / covered if covered else None,
        tuple(contributors), tuple(above_symbols), tuple(unavailable),
        "verified eligible watchlist; not complete market breadth")


def _realized_volatility_20d(closes: Mapping, as_of):
    rows = sorted((day, value) for day, value in closes.items() if day <= as_of)
    if len(rows) < 21 or rows[-1][0] != as_of:
        return None, 0, rows[-1][0].isoformat() if rows else None
    returns = [rows[index][1] / rows[index - 1][1] - 1 for index in range(len(rows) - 20, len(rows))]
    mean = sum(returns, Decimal("0")) / Decimal(len(returns))
    variance = sum((value - mean) ** 2 for value in returns) / Decimal(len(returns) - 1)
    annualized = variance.sqrt() * Decimal(str(sqrt(252))) * 100
    return annualized, len(returns), rows[-1][0].isoformat()
