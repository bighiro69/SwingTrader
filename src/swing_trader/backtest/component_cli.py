from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime
import hashlib
import json
from pathlib import Path

from swing_trader.backtest.component_research import (
    ComponentResearchAnalyzer, ResearchCohort, SQLiteComponentStudyRepository,
)
from swing_trader.data.historical_bars import DailyBar


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Analyze exploratory component outcomes from two independent SIP backtest runs")
    parser.add_argument("dataset", help="Prepared candles.json containing indicator warm-up and SPY")
    parser.add_argument("--manifest", required=True, help="Prepared dataset manifest; must certify SIP and split adjustment")
    parser.add_argument("--backtest-database", required=True, help="SQLite database containing both immutable source runs")
    parser.add_argument("--development-run", required=True)
    parser.add_argument("--out-of-sample-run", required=True)
    parser.add_argument("--cohort", required=True, help="JSON file with name, symbols, source_description and optional current_watchlist=true")
    parser.add_argument("--output", help="Optional JSON output path")
    args = parser.parse_args(argv)
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    if manifest.get("feed", "").lower() != "sip" or manifest.get("adjustment") != "split":
        parser.error("component studies require a SIP, split-adjusted prepared dataset")
    bars_doc = json.loads(Path(args.dataset).read_text(encoding="utf-8"))
    expected_hash = manifest.get("content_hashes", {}).get(Path(args.dataset).name)
    if not expected_hash or hashlib.sha256(Path(args.dataset).read_bytes()).hexdigest() != expected_hash:
        parser.error("dataset candle file does not match the supplied preparation manifest")
    bars = tuple(DailyBar(item["symbol"], datetime.fromisoformat(item["timestamp"]),
        float(item["open"]), float(item["high"]), float(item["low"]), float(item["close"]),
        float(item["volume"])) for item in bars_doc)
    cohort_data = json.loads(Path(args.cohort).read_text(encoding="utf-8"))
    cohort = ResearchCohort(cohort_data["name"], tuple(cohort_data["symbols"]),
        cohort_data["source_description"], bool(cohort_data.get("current_watchlist", False)))
    from swing_trader.backtest.engine import SQLiteBacktestRepository
    store = SQLiteBacktestRepository(args.backtest_database)
    development, out_of_sample = store.get(args.development_run), store.get(args.out_of_sample_run)
    if development is None or out_of_sample is None:
        parser.error("both source backtest run IDs must exist in the selected SQLite database")
    report = ComponentResearchAnalyzer().analyze(development, out_of_sample,
        bars=bars, cohort=cohort, feed=manifest["feed"], adjustment=manifest["adjustment"])
    SQLiteComponentStudyRepository(args.backtest_database).persist(report)
    result = json.dumps(asdict(report), default=str, indent=2)
    if args.output:
        Path(args.output).write_text(result + "\n", encoding="utf-8")
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
