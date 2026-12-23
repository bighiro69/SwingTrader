from __future__ import annotations

from dataclasses import asdict, replace
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
import hashlib
import json
from typing import Any, Sequence

from swing_trader.analysis.models import AnalysisScanResult
from swing_trader.data.historical_bars import DailyBar


def serialize_scan(
    result: AnalysisScanResult,
    *,
    scan_id: str | None = None,
) -> str:
    payload = asdict(result)
    payload.pop("input_bars")
    if scan_id is not None:
        payload["scan_id"] = scan_id
    return json.dumps(
        payload,
        default=_json_value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )


def serialize_input_bars(bars: Sequence[DailyBar]) -> str:
    values = [
        {
            "symbol": bar.symbol,
            "timestamp": bar.timestamp.isoformat(),
            "open": bar.open,
            "high": bar.high,
            "low": bar.low,
            "close": bar.close,
            "volume": bar.volume,
            "vwap": bar.vwap,
            "trade_count": bar.trade_count,
        }
        for bar in sorted(bars, key=lambda item: (item.symbol, item.timestamp))
    ]
    return json.dumps(values, sort_keys=True, separators=(",", ":"), allow_nan=False)


def input_bars_hash(bars: Sequence[DailyBar]) -> str:
    return hashlib.sha256(serialize_input_bars(bars).encode("utf-8")).hexdigest()


def scan_key(result: AnalysisScanResult) -> str:
    key_material = (
        serialize_scan(result, scan_id="")
        + ":"
        + input_bars_hash(result.input_bars)
    )
    return hashlib.sha256(key_material.encode("utf-8")).hexdigest()


def with_scan_id(result: AnalysisScanResult) -> AnalysisScanResult:
    return replace(result, scan_id=scan_key(result))


def deserialize_input_bars(payload: str) -> tuple[DailyBar, ...]:
    try:
        rows: Any = json.loads(payload)
        if not isinstance(rows, list):
            raise ValueError("input candle payload must be an array")
        return tuple(
            DailyBar(
                symbol=row["symbol"],
                timestamp=datetime.fromisoformat(row["timestamp"]),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row["volume"]),
                vwap=float(row["vwap"]) if row["vwap"] is not None else None,
                trade_count=int(row["trade_count"])
                if row["trade_count"] is not None
                else None,
            )
            for row in rows
        )
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Stored analysis input candles are malformed.") from exc


def _json_value(value: object) -> str | int | float | None:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    raise TypeError(f"Unsupported JSON value: {type(value).__name__}")
