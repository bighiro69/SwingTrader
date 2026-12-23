from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path

from swing_trader.data.historical_bars import DailyBar
from swing_trader.storage import SQLiteDatabase, SQLiteTraderIntelligenceRepository
from swing_trader.trader_intelligence.models import (
    InternalCandidate, ObservationKind, SignalType, TraderObservation, VerificationStatus,
)
from swing_trader.trader_intelligence.registry import TraderRegistry
from swing_trader.trader_intelligence.service import TraderIntelligenceService, make_observation_id

UTC = timezone.utc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Import and compare public trader observations; observation-only")
    parser.add_argument("--database", required=True, help="SQLite database path")
    sub = parser.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import", help="Import manually/API/feed-collected observation metadata and source URLs")
    imp.add_argument("observations", help="JSON array; stores metadata and URL, not source content")
    compare = sub.add_parser("compare", help="Compare observations with independently generated candidate records")
    compare.add_argument("--run-id", required=True)
    compare.add_argument("--candidates", required=True)
    compare.add_argument("--candles", required=True)
    compare.add_argument("--horizon-sessions", type=int, default=20)
    args = parser.parse_args(argv)
    repository = SQLiteTraderIntelligenceRepository(SQLiteDatabase(f"sqlite:///{Path(args.database).resolve()}"))
    registry = TraderRegistry()
    repository.persist_profiles(registry.all())
    if args.command == "import":
        rows = json.loads(Path(args.observations).read_text(encoding="utf-8"))
        imported = 0
        for row in rows:
            row = dict(row)
            published = _dt(row.get("published_at"))
            retrieved = _dt(row.get("retrieved_at")) or datetime.now(UTC)
            row["published_at"], row["retrieved_at"] = published, retrieved
            row["signal_type"] = SignalType(row["signal_type"])
            row["observation_kind"] = ObservationKind(row["observation_kind"])
            row["verification_status"] = VerificationStatus(row.get("verification_status", "UNVERIFIED"))
            for key in ("disclosed_entry", "disclosed_stop", "disclosed_target"):
                row[key] = Decimal(str(row[key])) if row.get(key) is not None else None
            row["quality_limitations"] = tuple(row.get("quality_limitations", ()))
            row.setdefault("publication_time_verified", False)
            row.setdefault("actual_trade_explicit", False)
            row.setdefault("observation_id", make_observation_id({**row,
                "published_at": published.isoformat() if published else None,
                "retrieved_at": None}))
            imported += int(repository.persist_observation(TraderObservation(**row)))
        print(json.dumps({"imported": imported, "submitted": len(rows),
            "stored_observations": len(repository.get_observations())}, indent=2))
        return 0

    candidate_rows = json.loads(Path(args.candidates).read_text(encoding="utf-8"))
    candidates = tuple(InternalCandidate(row["candidate_id"], row["symbol"], row["strategy"],
        _dt(row["signal_at"]), row["market_regime"], Decimal(str(row["reference_price"])))
        for row in candidate_rows)
    bar_rows = json.loads(Path(args.candles).read_text(encoding="utf-8"))
    bars = tuple(DailyBar(row["symbol"], _dt(row["timestamp"]), float(row["open"]),
        float(row["high"]), float(row["low"]), float(row["close"]), float(row["volume"]))
        for row in bar_rows)
    by_symbol: dict[str, list[DailyBar]] = {}
    for bar in bars:
        by_symbol.setdefault(bar.symbol.upper(), []).append(bar)
    comparisons, summaries = TraderIntelligenceService().compare(run_id=args.run_id,
        candidates=candidates, observations=repository.get_observations(),
        bars_by_symbol=by_symbol, horizon_sessions=args.horizon_sessions)
    repository.persist_comparisons(comparisons)
    print(json.dumps({"run_id": args.run_id, "comparisons": [asdict(row) for row in comparisons],
        "summaries": [asdict(row) for row in summaries], "observation_only": True},
        indent=2, default=str))
    return 0


def _dt(value: str | None) -> datetime | None:
    if value is None:
        return None
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("all supplied timestamps must include a UTC offset")
    return result


if __name__ == "__main__":
    raise SystemExit(main())
