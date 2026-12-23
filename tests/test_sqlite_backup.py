import sqlite3

import pytest

from swing_trader.storage.backup import SQLiteBackupError, backup_database, restore_database


def _db(path, *, dataset, records):
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE history (dataset_metadata TEXT, research_record TEXT)")
        connection.executemany("INSERT INTO history VALUES (?, ?)", [(dataset, item) for item in records])


def _rows(path):
    with sqlite3.connect(path) as connection:
        return connection.execute("SELECT * FROM history ORDER BY research_record").fetchall()


def test_online_backup_and_restore_preserve_dataset_and_research_records(tmp_path):
    source = tmp_path / "research.sqlite"
    backup = tmp_path / "research-backup.sqlite"
    restored = tmp_path / "restored.sqlite"
    _db(source, dataset="provider=sip;adjustment=split", records=("scan-1", "notification-1"))

    assert backup_database(source, backup) == backup
    assert restore_database(backup, restored) == (restored, None)
    assert _rows(restored) == _rows(source)


def test_backup_refuses_overwrite_and_restore_requires_explicit_replace(tmp_path):
    first, second = tmp_path / "one.sqlite", tmp_path / "two.sqlite"
    _db(first, dataset="sip", records=("run-a",))
    _db(second, dataset="iex", records=("run-b",))

    with pytest.raises(SQLiteBackupError, match="already exists"):
        backup_database(first, second)
    with pytest.raises(SQLiteBackupError, match="pass replace"):
        restore_database(first, second)

    restored, safeguard = restore_database(first, second, replace=True)
    assert restored == second
    assert safeguard is not None and safeguard.is_file()
    assert _rows(second) == _rows(first)
    assert _rows(safeguard) == [("iex", "run-b")]


def test_backup_rejects_invalid_database_and_same_path(tmp_path):
    source, invalid = tmp_path / "research.sqlite", tmp_path / "broken.sqlite"
    _db(source, dataset="sip", records=("scan-1",))
    invalid.write_text("not sqlite", encoding="utf-8")
    with pytest.raises(SQLiteBackupError):
        backup_database(invalid, tmp_path / "copy.sqlite")
    with pytest.raises(SQLiteBackupError, match="differ"):
        backup_database(source, source)
