"""Opt-in process scheduler for one XNYS research scan per session."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import sys
import time

import exchange_calendars as xcals

from swing_trader.research.daily import DailyResearchError, DailyResearchRunner, session_readiness

UTC = timezone.utc


def next_eligible_at(now: datetime, delay: timedelta, calendar=None) -> datetime:
    calendar = calendar or xcals.get_calendar("XNYS")
    readiness = session_readiness(now, delay=delay, calendar=calendar)
    if readiness.ready:
        label = readiness.next_session.isoformat()
        close = calendar.session_close(label).to_pydatetime().astimezone(UTC)
        return close + delay
    if readiness.session_close is not None:
        return readiness.session_close
    label = readiness.next_session.isoformat()
    return calendar.session_close(label).to_pydatetime().astimezone(UTC) + delay


class SchedulerStatus:
    def __init__(self, database_path: str):
        self.path = database_path
        import sqlite3
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS research_scheduler_status (
                id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL,
                pid INTEGER NOT NULL, started_at TEXT NOT NULL, heartbeat_at TEXT NOT NULL,
                next_run_at TEXT, last_error_type TEXT)""")

    def update(self, *, enabled: bool, started: datetime, next_run: datetime | None,
               error_type: str | None = None) -> None:
        import sqlite3
        now = datetime.now(UTC).isoformat()
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO research_scheduler_status VALUES (1, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled, pid=excluded.pid, "
                "heartbeat_at=excluded.heartbeat_at, next_run_at=excluded.next_run_at, "
                "last_error_type=excluded.last_error_type",
                (int(enabled), os.getpid(), started.isoformat(), now,
                 next_run.isoformat() if next_run else None, error_type))


def run_forever(runner: DailyResearchRunner, *, poll_seconds: int = 30,
                recover_interrupted: bool = False, sleep=time.sleep,
                now_provider=lambda: datetime.now(UTC)) -> None:
    if poll_seconds < 1:
        raise ValueError("poll_seconds must be positive")
    delay = timedelta(minutes=runner.settings.alpaca_sip_delay_minutes) if runner.settings.alpaca_data_feed == "sip" else timedelta(0)
    status = SchedulerStatus(runner.database_path)
    started, last_error = now_provider(), None
    attempted_session = None
    try:
        while True:
            now = now_provider()
            ready = session_readiness(now, delay=delay)
            already_attempted = ready.ready and attempted_session == ready.session_date
            next_run = (next_eligible_at(now, delay) if already_attempted else
                now if ready.ready else next_eligible_at(now, delay))
            status.update(enabled=True, started=started, next_run=next_run, error_type=last_error)
            if ready.ready and not already_attempted:
                attempted_session = ready.session_date
                try:
                    runner.run(recover=recover_interrupted)
                    last_error = None
                except DailyResearchError as exc:
                    # A completed/in-progress session claim is the durable duplicate guard.
                    if "already completed" not in str(exc) and "already in progress" not in str(exc):
                        last_error = type(exc).__name__
                except Exception as exc:
                    last_error = type(exc).__name__
            sleep(poll_seconds)
    finally:
        status.update(enabled=False, started=started, next_run=None, error_type=last_error)


def main(argv: list[str] | None = None) -> int:
    from swing_trader.research.cli import main as research_main
    return research_main(["--schedule", *(sys.argv[1:] if argv is None else argv)])
