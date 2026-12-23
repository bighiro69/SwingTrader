from __future__ import annotations

import argparse
import json
from pathlib import Path
import signal
import sys
import time
from datetime import datetime, timedelta, timezone

from swing_trader.analysis.market_references import DEFAULT_SECTOR_ETFS
from swing_trader.research.daily import DailyResearchRunner, session_readiness


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one session-aware, read-only SwingTrader daily research scan")
    parser.add_argument("config", nargs="?", help="JSON object with a bounded symbols array")
    parser.add_argument("--database", help="Shared local SQLite database path")
    parser.add_argument("--recover", action="store_true", help="Retry a failed or stale interrupted session run")
    parser.add_argument("--check-session", action="store_true", help="Print session readiness without provider calls")
    parser.add_argument("--feed", choices=("iex", "sip"), help="Select the market-data feed explicitly")
    parser.add_argument("--schedule", action="store_true", help="Opt in to a continuous XNYS-aware scheduler")
    parser.add_argument("--quiet-progress", action="store_true", help="Suppress live per-provider scan progress")
    parser.add_argument("--wait-for-session", action="store_true",
        help="Wait until the current XNYS close plus configured feed delay, then run once")
    parser.add_argument("--test-telegram", action="store_true",
        help="Send one harmless test message and exit without session checks or a scan")
    args = parser.parse_args(argv)
    if args.wait_for_session and args.schedule:
        parser.error("--wait-for-session is a one-shot mode and cannot be combined with --schedule")
    if args.test_telegram:
        from swing_trader.config import get_settings
        from swing_trader.notifications import TelegramNotifier
        settings = get_settings()
        result = TelegramNotifier(settings.telegram_bot_token,
            settings.telegram_chat_id).test_connection()
        print(json.dumps({"telegram_test": "delivered" if result.delivered else "failed",
            "detail": result.detail}))
        return 0 if result.delivered else 1
    if args.check_session:
        from swing_trader.config import get_settings
        feed = args.feed or get_settings().alpaca_data_feed
        delay = timedelta(minutes=get_settings().alpaca_sip_delay_minutes) if feed == "sip" else timedelta(0)
        print(json.dumps(session_readiness(datetime.now(timezone.utc), delay=delay).__dict__, default=str, indent=2))
        return 0
    if not args.config:
        parser.error("config is required unless --test-telegram or --check-session is selected")
    if not args.database:
        parser.error("--database is required for a daily scan")
    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    symbols = config.get("symbols")
    if not isinstance(symbols, list):
        parser.error("config must contain a symbols array")
    def progress(event):
        print("[research] " + json.dumps(event, sort_keys=True), file=sys.stderr, flush=True)
    runner = DailyResearchRunner(args.database, symbols=symbols, feed=args.feed,
        market_regime_configuration=config.get("market_regime_configuration", "exact_index"),
        sector_reference_symbols=config.get("sector_reference_symbols", DEFAULT_SECTOR_ETFS),
        progress_callback=None if args.quiet_progress else progress)
    if args.wait_for_session:
        def stop_requested(_signum, _frame):
            raise KeyboardInterrupt
        previous_handler = signal.signal(signal.SIGTERM, stop_requested)
        try:
            feed = args.feed or runner.settings.alpaca_data_feed
            delay = timedelta(minutes=runner.settings.alpaca_sip_delay_minutes) if feed == "sip" else timedelta(0)
            print("[research] waiting for XNYS session close and feed availability", file=sys.stderr, flush=True)
            initial_readiness = session_readiness(datetime.now(timezone.utc), delay=delay)
            if not initial_readiness.is_session:
                print("[research] no XNYS session today; one-shot run skipped", file=sys.stderr, flush=True)
                return 0
            while True:
                now = datetime.now(timezone.utc)
                readiness = session_readiness(now, delay=delay)
                if not readiness.is_session:
                    print("[research] XNYS session ended before readiness; one-shot run skipped", file=sys.stderr, flush=True)
                    return 0
                if readiness.ready:
                    break
                from swing_trader.research.scheduler import next_eligible_at
                eligible_at = next_eligible_at(now, delay)
                time.sleep(min(30, max(1, int((eligible_at - now).total_seconds()))))
            result = runner.run(recover=args.recover)
        except KeyboardInterrupt:
            print("[research] shutdown requested; run marked interrupted if it had started", file=sys.stderr, flush=True)
            return 130
        finally:
            signal.signal(signal.SIGTERM, previous_handler)
        print(json.dumps(result.__dict__, default=str, indent=2))
        return 0
    if args.schedule:
        if config.get("schedule", {}).get("enabled") is not True:
            parser.error("--schedule requires schedule.enabled=true in the JSON configuration")
        from swing_trader.research.scheduler import run_forever
        schedule = config.get("schedule", {})
        run_forever(runner, poll_seconds=int(schedule.get("poll_seconds", 30)),
            recover_interrupted=schedule.get("recover_interrupted", False) is True)
        return 0
    result = runner.run(recover=args.recover)
    print(json.dumps(result.__dict__, default=str, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
