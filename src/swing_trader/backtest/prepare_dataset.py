from __future__ import annotations

import argparse
from datetime import date
from pathlib import Path

from swing_trader.backtest.dataset import prepare_from_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prepare and report a bounded SwingTrader historical research dataset")
    parser.add_argument("config", help="JSON with symbols, optional CIK mappings, dates and sourced research sidecar")
    parser.add_argument("--output-dir", required=True, help="Directory for candles.json and manifest.json")
    parser.add_argument("--database", required=True, help="Local SQLite cache database path")
    parser.add_argument("--refresh", action="store_true", help="Re-request cached provider data")
    parser.add_argument("--feed", choices=("iex", "sip"),
        help="Explicit historical candle feed; use a fresh database when changing feed")
    parser.add_argument("--include-current-assets", action="store_true",
        help="Fetch a current Alpaca asset directory snapshot for diagnostics only; never used historically")
    parser.add_argument("--collect-forward-snapshots", action="store_true",
        help="Persist timestamped current universe, SEC mapping and configured earnings snapshots")
    args = parser.parse_args(argv)
    manifest = prepare_from_config(args.config, output_dir=args.output_dir,
        database_path=args.database, refresh=args.refresh,
        include_current_asset_snapshot=args.include_current_assets, feed=args.feed)
    if args.collect_forward_snapshots:
        from swing_trader.config import get_settings
        from swing_trader.data.finnhub_calendar import FinnhubEarningsCalendarProvider
        from swing_trader.data.forward_collection import ForwardSnapshotCollector
        from swing_trader.data.sec_reference import SECReferenceDataProvider
        from swing_trader.storage.provider_snapshots import SQLiteProviderSnapshotRepository
        from swing_trader.universe.alpaca import AlpacaAssetUniverseProvider
        settings = get_settings()
        collector = ForwardSnapshotCollector(SQLiteProviderSnapshotRepository(args.database),
            assets=AlpacaAssetUniverseProvider(settings) if settings.alpaca_api_key and settings.alpaca_api_secret else None,
            sec=SECReferenceDataProvider(settings) if settings.sec_user_agent else None,
            finnhub=FinnhubEarningsCalendarProvider(settings) if settings.finnhub_api_key else None)
        today = date.today()
        snapshots = collector.collect(calendar_start=today, calendar_end=today)
        print(f"forward_snapshots_persisted={len(snapshots)}")
    print(manifest.to_json(), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
