"""Exploratory component studies over independently simulated SIP backtest runs.

This module reports associations among completed simulated trades and candidate
features. It is deliberately separate from qualification and authorization.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
import hashlib
import json
import sqlite3
from typing import Mapping, Sequence

from swing_trader.data.historical_bars import DailyBar


GATE_NOT_EVALUATED = "NOT_REEVALUATED_BY_COMPONENT_STUDY"
GATE_STATUS = {name: GATE_NOT_EVALUATED for name in (
    "classification", "fundamentals", "earnings", "VIX", "market_breadth", "portfolio_risk")}


@dataclass(frozen=True)
class ResearchCohort:
    name: str
    symbols: tuple[str, ...]
    source_description: str
    current_watchlist: bool = False

    def __post_init__(self):
        clean = tuple(dict.fromkeys(symbol.strip().upper() for symbol in self.symbols if symbol.strip()))
        if not self.name.strip() or not clean or not self.source_description.strip():
            raise ValueError("component studies require a named, explicit symbol cohort and source description")
        object.__setattr__(self, "symbols", clean)


@dataclass(frozen=True)
class ComponentMetric:
    dimension: str
    category: str
    trades: int
    sample_size: int
    win_rate_pct: Decimal | None
    mean_return_pct: Decimal | None
    median_return_pct: Decimal | None
    p25_return_pct: Decimal | None
    p75_return_pct: Decimal | None
    expectancy_pct: Decimal | None
    mean_spy_return_pct: Decimal | None
    median_spy_return_pct: Decimal | None
    mean_excess_vs_spy_pct: Decimal | None
    sequential_drawdown_pct: Decimal | None
    open_trades_excluded: int
    unavailable_feature_count: int


@dataclass(frozen=True)
class ComponentStudyReport:
    study_id: str
    cohort: ResearchCohort
    feed: str
    adjustment: str
    development_run_id: str
    development_range: tuple[date, date]
    out_of_sample_run_id: str
    out_of_sample_range: tuple[date, date]
    development: tuple[ComponentMetric, ...]
    out_of_sample: tuple[ComponentMetric, ...]
    development_source_portfolio_drawdown_pct: Decimal | None
    out_of_sample_source_portfolio_drawdown_pct: Decimal | None
    limitations: tuple[str, ...]
    authorization_gate_status: Mapping[str, str]
    exploratory_only: bool = True
    complete_strategy_backtest: bool = False
    component_bin_policy: str = "RS: <60/60-79/80-89/90+; VCP: <50/50-74/75+; participation: <40/40-60/>60, descriptive bins only."


class ComponentResearchAnalyzer:
    """Compare outcome associations over development and independent OOS runs."""

    def analyze(self, development_run, out_of_sample_run, *, bars: Sequence[DailyBar],
                cohort: ResearchCohort, feed: str, adjustment: str) -> ComponentStudyReport:
        if feed.lower() != "sip" or adjustment.lower() != "split":
            raise ValueError("component research requires explicitly consolidated SIP, split-adjusted candles")
        dev_start, dev_end = _date(_get(development_run, "start")), _date(_get(development_run, "end"))
        test_start, test_end = _date(_get(out_of_sample_run, "start")), _date(_get(out_of_sample_run, "end"))
        if dev_start > dev_end or test_start > test_end or dev_end >= test_start:
            raise ValueError("development and out-of-sample runs must be valid, nonoverlapping chronological ranges")
        bar_map: dict[str, dict[date, Decimal]] = {}
        for bar in bars:
            if bar.timestamp.tzinfo is None or bar.timestamp.utcoffset() is None:
                continue
            bar_map.setdefault(bar.symbol.upper(), {})[bar.timestamp.date()] = Decimal(str(bar.close))
        if "SPY" not in bar_map:
            raise ValueError("SPY candles are required for matched-horizon benchmark comparisons")
        dev_metrics = self._metrics(development_run, bar_map, cohort, dev_start, dev_end)
        test_metrics = self._metrics(out_of_sample_run, bar_map, cohort, test_start, test_end)
        limitations = [
            "Exploratory component associations only; no omitted gate is represented as PASS and this report is not a complete strategy backtest.",
            "Only trades actually simulated and closed in each source run enter return distributions; open/unfilled trades are listed as excluded.",
            "SPY outcomes use split-adjusted close-to-close returns over each trade's entry/exit session window; dividends are excluded.",
            "Sequential component drawdown compounds trade returns in exit order and is not portfolio drawdown; use each source run's portfolio drawdown separately.",
            "Source-run gate evidence, universe history, and data limitations remain authoritative; component analysis does not repair missing historical evidence.",
            "Selected-symbol cohorts may be incomplete or selected after observing current survivors.",
        ]
        if cohort.current_watchlist:
            limitations.append("SURVIVORSHIP BIAS: this cohort is a current watchlist applied historically; delisted and former constituents are not represented.")
        for label, run in (("development", development_run), ("out-of-sample", out_of_sample_run)):
            limitations.extend(f"{label} source run: {item}" for item in (_get(run, "data_quality", ()) or ()))
            strict = _get(_get(run, "policy", {}), "strict_pit", False)
            limitations.append(f"{label} source run strict_pit={bool(strict)}; component study does not independently verify gate provenance.")
        canonical = {"dev": _get(development_run, "run_id"), "oos": _get(out_of_sample_run, "run_id"),
            "cohort": asdict(cohort), "feed": feed.lower(), "adjustment": adjustment.lower()}
        study_id = hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()
        return ComponentStudyReport(study_id, cohort, feed.lower(), adjustment.lower(),
            str(_get(development_run, "run_id")), (dev_start, dev_end),
            str(_get(out_of_sample_run, "run_id")), (test_start, test_end),
            dev_metrics, test_metrics,
            _dec_or_none(_get(_get(development_run, "metrics", {}), "max_drawdown_pct")),
            _dec_or_none(_get(_get(out_of_sample_run, "metrics", {}), "max_drawdown_pct")),
            tuple(limitations), GATE_STATUS)

    @staticmethod
    def _metrics(run, bar_map, cohort, start, end):
        trades = tuple(_get(run, "trades", ()))
        closed = [trade for trade in trades if _get(trade, "exit_session") is not None
            and start <= _date(_get(trade, "entry_session")) <= end
            and str(_get(trade, "symbol", "")).upper() in cohort.symbols]
        open_excluded = sum(1 for trade in trades if _get(trade, "exit_session") is None
            and start <= _date(_get(trade, "entry_session")) <= end
            and str(_get(trade, "symbol", "")).upper() in cohort.symbols)
        features = []
        for trade in closed:
            entry, exit_ = _date(_get(trade, "entry_session")), _date(_get(trade, "exit_session"))
            symbol = str(_get(trade, "symbol", "")).upper()
            notional = Decimal(str(_get(trade, "average_entry"))) * Decimal(str(_get(trade, "quantity", "0")))
            pnl = Decimal(str(_get(trade, "realized_net_pnl", "0")))
            ret = pnl / notional * 100 if notional > 0 else None
            spy = bar_map["SPY"]
            spy_ret = (spy[exit_] / spy[entry] - 1) * 100 if entry in spy and exit_ in spy else None
            features.append({"trade": trade, "strategy": str(_get(trade, "strategy", "UNKNOWN")),
                "vcp": _dec_or_none(_get(trade, "vcp_confidence")),
                "rs": _dec_or_none(_get(trade, "rs_percentile")),
                "return": ret, "spy": spy_ret, "entry": entry, "exit": exit_,
                "market": _market_context(bar_map, cohort.symbols, entry)})
        dimensions = {
            "entry_strategy": lambda item: item["strategy"],
            "vcp_confidence": lambda item: _vcp_bin(item["vcp"]),
            "relative_strength_percentile": lambda item: _rs_bin(item["rs"]),
            "spy_proxy_trend": lambda item: item["market"]["trend"],
            "spy_realized_volatility_20d": lambda item: item["market"]["volatility_bin"],
            "selected_cohort_participation_sma50": lambda item: item["market"]["participation_bin"],
        }
        results = []
        for dimension, categorize in dimensions.items():
            categories = sorted({categorize(item) for item in features})
            for category in categories:
                group = [item for item in features if categorize(item) == category]
                valid = [item for item in group if item["return"] is not None]
                returns = [item["return"] for item in valid]
                spy_values = [item["spy"] for item in valid if item["spy"] is not None]
                excess = [item["return"] - item["spy"] for item in valid if item["spy"] is not None]
                results.append(ComponentMetric(dimension, category, len(group), len(valid),
                    Decimal(sum(value > 0 for value in returns) * 100) / len(returns) if returns else None,
                    _mean(returns), _quantile(returns, Decimal("0.5")),
                    _quantile(returns, Decimal("0.25")), _quantile(returns, Decimal("0.75")),
                    _mean(returns), _mean(spy_values), _quantile(spy_values, Decimal("0.5")),
                    _mean(excess), _sequential_drawdown(returns), open_excluded,
                    sum(1 for item in group if categorize(item) == "UNAVAILABLE")))
        return tuple(results)


def _market_context(bar_map, symbols, session):
    spy = sorted((day, value) for day, value in bar_map.get("SPY", {}).items() if day <= session)
    if not spy or spy[-1][0] != session:
        return {"trend": "UNAVAILABLE", "volatility": None, "volatility_bin": "UNAVAILABLE",
            "participation": None, "participation_bin": "UNAVAILABLE"}
    closes = [value for _, value in spy]
    if len(closes) >= 200:
        above50, above200 = closes[-1] > sum(closes[-50:]) / 50, closes[-1] > sum(closes[-200:]) / 200
        trend = "ABOVE_SMA50_AND_SMA200" if above50 and above200 else "ABOVE_SMA50_ONLY" if above50 else "BELOW_SMA50"
    else:
        trend = "UNAVAILABLE"
    volatility = None
    if len(closes) >= 21:
        returns = [closes[i] / closes[i - 1] - 1 for i in range(len(closes) - 20, len(closes))]
        mean = sum(returns, Decimal("0")) / 20
        variance = sum((value - mean) ** 2 for value in returns) / 19
        volatility = variance.sqrt() * Decimal("252").sqrt() * 100
    volatility_bin = ("UNAVAILABLE" if volatility is None else "LOW" if volatility < 20
        else "MID" if volatility <= 40 else "HIGH")
    measured, above = 0, 0
    for symbol in symbols:
        history = sorted((day, value) for day, value in bar_map.get(symbol, {}).items() if day <= session)
        if len(history) < 50 or history[-1][0] != session:
            continue
        measured += 1
        above += history[-1][1] > sum((value for _, value in history[-50:]), Decimal("0")) / 50
    participation = Decimal(above * 100) / measured if measured else None
    participation_bin = ("UNAVAILABLE" if participation is None else "LOW_<40" if participation < 40
        else "MID_40_TO_60" if participation <= 60 else "HIGH_>60")
    return {"trend": trend, "volatility": volatility, "volatility_bin": volatility_bin,
        "participation": participation, "participation_bin": participation_bin}


def _vcp_bin(value):
    return "UNAVAILABLE" if value is None else "LOW_<50" if value < 50 else "MID_50_TO_75" if value < 75 else "HIGH_75+"


def _rs_bin(value):
    return "UNAVAILABLE" if value is None else "LOW_<60" if value < 60 else "MID_60_TO_79" if value < 80 else "HIGH_80_TO_89" if value < 90 else "TOP_90+"


def _quantile(values, q):
    if not values:
        return None
    ordered = sorted(values)
    position = q * (len(ordered) - 1)
    lo, hi = int(position), min(int(position) + 1, len(ordered) - 1)
    fraction = position - lo
    return ordered[lo] * (1 - fraction) + ordered[hi] * fraction


def _mean(values):
    return sum(values, Decimal("0")) / len(values) if values else None


def _sequential_drawdown(returns):
    equity, peak, worst = Decimal("1"), Decimal("1"), Decimal("0")
    for value in returns:
        equity *= max(Decimal("0"), Decimal("1") + value / 100)
        peak = max(peak, equity)
        if peak:
            worst = max(worst, (peak - equity) / peak * 100)
    return worst if returns else None


def _get(value, name, default=None):
    return value.get(name, default) if isinstance(value, Mapping) else getattr(value, name, default)


def _date(value):
    return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])


def _dec_or_none(value):
    return None if value is None else Decimal(str(value))


class SQLiteComponentStudyRepository:
    """Immutable, idempotent persistence for component-study reports."""
    def __init__(self, path: str):
        self.path = path
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS component_research_runs (study_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")

    def persist(self, report: ComponentStudyReport):
        payload = json.dumps(asdict(report), default=str, sort_keys=True)
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT OR IGNORE INTO component_research_runs VALUES (?, ?)", (report.study_id, payload))
            stored = db.execute("SELECT payload FROM component_research_runs WHERE study_id=?", (report.study_id,)).fetchone()
            if stored is None or stored[0] != payload:
                raise ValueError("component study identifier conflicts with immutable stored result")

    def list(self):
        with sqlite3.connect(f"file:{self.path}?mode=ro", uri=True) as db:
            db.row_factory = sqlite3.Row
            return tuple(dict(row) for row in db.execute("SELECT study_id, payload FROM component_research_runs ORDER BY rowid DESC"))
