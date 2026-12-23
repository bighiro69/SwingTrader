"""Command line interface for safe SQLite database backup and restoration."""
from __future__ import annotations

import argparse
import sys

from swing_trader.storage.backup import SQLiteBackupError, backup_database, restore_database


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Safely back up or restore SwingTrader SQLite records")
    commands = parser.add_subparsers(dest="operation", required=True)
    backup = commands.add_parser("backup", help="Create a consistent online SQLite backup")
    backup.add_argument("source")
    backup.add_argument("destination")
    backup.add_argument("--overwrite", action="store_true")
    restore = commands.add_parser("restore", help="Restore a validated backup while the app is stopped")
    restore.add_argument("backup")
    restore.add_argument("destination")
    restore.add_argument("--replace", action="store_true", help="Replace destination after preserving a safety copy")
    args = parser.parse_args(argv)
    try:
        if args.operation == "backup":
            path = backup_database(args.source, args.destination, overwrite=args.overwrite)
            print(f"SQLite backup created: {path}")
        else:
            path, safeguard = restore_database(args.backup, args.destination, replace=args.replace)
            print(f"SQLite backup restored: {path}")
            if safeguard:
                print(f"Pre-restore safety copy: {safeguard}")
    except SQLiteBackupError as exc:
        print(f"SQLite backup operation failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
