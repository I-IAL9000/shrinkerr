"""A restore while the app has the database open: the write-ahead log beside it
belongs to the old database, and SQLite would replay it onto the restored one."""
import io
import sqlite3
from contextlib import closing

import pytest
from fastapi import UploadFile
from starlette.requests import Request

from backend.routes import settings as settings_routes


def _put(path: str, value: str, rows: int = 0) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA wal_autocheckpoint=0")
    db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('restore_probe', ?)", (value,))
    db.executemany("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                   [(f"filler_{i}", value * 200) for i in range(rows)])
    db.commit()
    return db


@pytest.mark.asyncio
async def test_a_restore_ignores_the_old_databases_write_ahead_log(test_db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings_routes, "DB_PATH", test_db)
    monkeypatch.setattr(settings_routes, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(settings_routes, "_signed_in_with_password", lambda request: True)
    _put(test_db, "in the backup").close()
    made = await settings_routes._do_create_backup()
    content = (tmp_path / "backups" / made["name"]).read_bytes()

    open_connection = _put(test_db, "after the backup", rows=300)  # its log isn't in the file yet
    try:
        await settings_routes.restore_backup(
            Request({"type": "http", "headers": []}), UploadFile(io.BytesIO(content), filename="b.zip"))
        with closing(sqlite3.connect(test_db)) as db:
            assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert db.execute("SELECT value FROM settings WHERE key = 'restore_probe'").fetchone() == ("in the backup",)
            assert db.execute("SELECT count(*) FROM settings WHERE key LIKE 'filler_%'").fetchone() == (0,)
    finally:
        open_connection.close()

    # The copy kept of the replaced database has what was only in its log.
    [kept] = (tmp_path / "backups").glob("shrinkerr_pre_restore_*.db")
    with closing(sqlite3.connect(kept)) as db:
        assert db.execute("SELECT value FROM settings WHERE key = 'restore_probe'").fetchone() == ("after the backup",)


@pytest.mark.asyncio
async def test_a_damaged_database_can_be_restored_over(test_db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings_routes, "DB_PATH", test_db)
    monkeypatch.setattr(settings_routes, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(settings_routes, "_signed_in_with_password", lambda request: True)
    _put(test_db, "in the backup").close()
    made = await settings_routes._do_create_backup()
    content = (tmp_path / "backups" / made["name"]).read_bytes()
    with open(test_db, "r+b") as f:
        f.seek(4096)
        f.write(b"\xff" * 4096 * 20)
    await settings_routes.restore_backup(
        Request({"type": "http", "headers": []}), UploadFile(io.BytesIO(content), filename="b.zip"))
    with closing(sqlite3.connect(test_db)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("SELECT value FROM settings WHERE key = 'restore_probe'").fetchone() == ("in the backup",)
