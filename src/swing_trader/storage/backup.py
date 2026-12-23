"""Atomic SQLite backup and restore using SQLite's online backup API."""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import tempfile


class SQLiteBackupError(RuntimeError):
    """A backup or restore could not be completed safely."""


def _integrity_check(path: Path) -> None:
    try:
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
            rows = db.execute("PRAGMA integrity_check").fetchall()
            if rows != [("ok",)]:
                raise SQLiteBackupError("SQLite integrity check failed")
    except sqlite3.Error as exc:
        raise SQLiteBackupError("Could not validate SQLite database") from exc


def _online_copy(source: Path, temporary: Path) -> None:
    try:
        with sqlite3.connect(source, timeout=30) as source_db:
            with sqlite3.connect(temporary, timeout=30) as destination_db:
                source_db.backup(destination_db, pages=256, sleep=0.05)
                destination_db.commit()
    except sqlite3.Error as exc:
        raise SQLiteBackupError("SQLite online backup failed") from exc
    _integrity_check(temporary)
    with temporary.open("rb") as handle:
        os.fsync(handle.fileno())


def backup_database(source: str | Path, destination: str | Path, *, overwrite: bool = False) -> Path:
    source_path, destination_path = Path(source).expanduser().resolve(), Path(destination).expanduser().resolve()
    if source_path == destination_path:
        raise SQLiteBackupError("Backup destination must differ from source")
    if not source_path.is_file():
        raise SQLiteBackupError("Source SQLite database does not exist")
    if destination_path.exists() and not overwrite:
        raise SQLiteBackupError("Backup destination already exists")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{destination_path.name}.", suffix=".tmp",
        dir=destination_path.parent)
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        _online_copy(source_path, temporary)
        os.replace(temporary, destination_path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return destination_path


def restore_database(backup: str | Path, destination: str | Path, *, replace: bool = False) -> tuple[Path, Path | None]:
    backup_path, destination_path = Path(backup).expanduser().resolve(), Path(destination).expanduser().resolve()
    if backup_path == destination_path:
        raise SQLiteBackupError("Restore source must differ from destination")
    if not backup_path.is_file():
        raise SQLiteBackupError("Backup file does not exist")
    _integrity_check(backup_path)
    if destination_path.exists() and not replace:
        raise SQLiteBackupError("Destination exists; pass replace explicitly to restore over it")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    safeguard = None
    if destination_path.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        safeguard = destination_path.with_name(f"{destination_path.name}.pre-restore-{stamp}.sqlite")
        backup_database(destination_path, safeguard)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{destination_path.name}.", suffix=".restore",
        dir=destination_path.parent)
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        _online_copy(backup_path, temporary)
        # A database must be offline while restoring. Removing stale sidecars is
        # safe only under that documented precondition.
        Path(f"{destination_path}-wal").unlink(missing_ok=True)
        Path(f"{destination_path}-shm").unlink(missing_ok=True)
        os.replace(temporary, destination_path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return destination_path, safeguard
