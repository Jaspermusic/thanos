"""Coverage for the automatic SQLite backup service (services/db_backup.py)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from httpx import AsyncClient

from app.services import db_backup as db_backup_module

pytestmark = pytest.mark.asyncio


async def test_run_backup_creates_a_snapshot_file(client: AsyncClient, tmp_path: Path, monkeypatch):
    # `client` fixture already points db_module.engine at an isolated sqlite
    # file under tmp_path - redirect BACKUP_DIR there too so this test never
    # touches the real repo's data/backups directory.
    backup_dir = tmp_path / "backups"
    monkeypatch.setattr(db_backup_module, "BACKUP_DIR", backup_dir)

    result = await db_backup_module.run_backup()

    assert result.success is True
    assert result.path is not None
    assert Path(result.path).exists()
    assert Path(result.path).stat().st_size > 0


async def test_run_backup_prunes_old_snapshots(client: AsyncClient, tmp_path: Path, monkeypatch):
    backup_dir = tmp_path / "backups"
    monkeypatch.setattr(db_backup_module, "BACKUP_DIR", backup_dir)

    for _ in range(5):
        result = await db_backup_module.run_backup(keep=2)
        assert result.success is True

    remaining = db_backup_module.list_backups()
    assert len(remaining) == 2


async def test_restore_swaps_in_a_new_inode_instead_of_overwriting(client: AsyncClient, tmp_path: Path, monkeypatch):
    """The live file must be *replaced* by an atomic rename, never written
    over in place.

    `engine.dispose()` cannot close connections that are currently checked
    out, and one always is: every authenticated request holds a session for
    its whole lifetime through the auth dependency - including the request
    performing the restore. Overwriting the same inode leaves those live
    connections attached to a database that changed underneath them, which
    produced permanent "database is locked" failures and risked corruption.
    Renaming a staged file into place gives the new database a fresh inode,
    so stale connections harmlessly finish with the old, unlinked one.
    """
    backup_dir = tmp_path / "backups"
    monkeypatch.setattr(db_backup_module, "BACKUP_DIR", backup_dir)

    snapshot = await db_backup_module.run_backup()
    assert snapshot.success

    live_path = db_backup_module._live_db_path()
    inode_before = live_path.stat().st_ino

    result = await db_backup_module.restore_from_file(Path(snapshot.path))
    assert result.success is True, result.error

    assert live_path.stat().st_ino != inode_before
    # The staging file must never be left behind.
    assert not live_path.with_name(live_path.name + ".restore-incoming").exists()


async def test_restore_leaves_the_database_in_wal_mode(client: AsyncClient, tmp_path: Path, monkeypatch):
    """`VACUUM INTO` output is in rollback-journal mode. Converting to WAL
    needs an exclusive lock and SQLite does *not* invoke the busy handler
    for that conversion, so leaving it to the connection pool means several
    connections race for it the instant traffic resumes and the losers fail
    outright. It has to be done once, up front."""
    import sqlite3

    backup_dir = tmp_path / "backups"
    monkeypatch.setattr(db_backup_module, "BACKUP_DIR", backup_dir)

    snapshot = await db_backup_module.run_backup()
    result = await db_backup_module.restore_from_file(Path(snapshot.path))
    assert result.success is True, result.error

    with sqlite3.connect(db_backup_module._live_db_path(), timeout=10) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


async def test_app_keeps_working_after_a_restore(client: AsyncClient, admin_token: str, tmp_path: Path, monkeypatch):
    """End-to-end regression for the same bug: ordinary requests (which
    open new pooled connections) must succeed immediately after a restore,
    not fail with "database is locked"."""
    monkeypatch.setattr(db_backup_module, "BACKUP_DIR", tmp_path / "backups")
    headers = {"Authorization": f"Bearer {admin_token}"}

    created = await client.post(
        "/api/teams",
        json={"key": "post-restore", "name": "Post Restore"},
        headers=headers,
    )
    assert created.status_code == 201, created.text

    snapshot = await db_backup_module.run_backup()
    restored = await db_backup_module.restore_from_file(Path(snapshot.path))
    assert restored.success is True, restored.error

    for _ in range(5):
        resp = await client.get("/api/teams", headers=headers)
        assert resp.status_code == 200, resp.text
    assert "post-restore" in [t["key"] for t in resp.json()]


async def test_snapshot_falls_back_to_backup_api_on_old_sqlite(tmp_path, monkeypatch):
    """A host whose SQLite predates 3.27 has no `VACUUM INTO` at all - the
    statement is a parse error, not a runtime one. The snapshot must still
    succeed there via the online backup API, and the result must be a real,
    readable database rather than a truncated file."""
    from app.services import db_backup

    calls: list[str] = []

    def _no_vacuum_into() -> bool:
        calls.append("checked")
        return False

    monkeypatch.setattr(db_backup, "supports_vacuum_into", _no_vacuum_into)
    monkeypatch.setattr(db_backup, "BACKUP_DIR", tmp_path)

    dest = tmp_path / "thanos-fallback.db"
    result = await db_backup.snapshot_to(dest)

    assert calls, "the version check should have been consulted"
    assert result.success, result.error
    assert dest.exists()
    assert not (tmp_path / "thanos-fallback.db.partial").exists()

    # The copy must be a usable database carrying the live schema.
    with sqlite3.connect(dest) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "users" in tables


async def test_snapshot_falls_back_when_vacuum_into_raises(tmp_path, monkeypatch):
    """Even if the version looks new enough, a VACUUM INTO that blows up
    for any other reason must not cost us the backup."""
    from app.services import db_backup

    monkeypatch.setattr(db_backup, "supports_vacuum_into", lambda: True)
    monkeypatch.setattr(db_backup, "BACKUP_DIR", tmp_path)

    def _explode(_statement: str):
        raise sqlite3.OperationalError('near "INTO": syntax error')

    monkeypatch.setattr(db_backup, "text", _explode)
    dest = tmp_path / "thanos-raise-fallback.db"
    result = await db_backup.snapshot_to(dest)

    assert result.success, result.error
    assert dest.exists() and dest.stat().st_size > 0


async def test_backup_api_copy_leaves_no_partial_file_on_failure(tmp_path):
    """A copy that dies part-way must not leave something that looks like a
    finished snapshot lying in the backups directory."""
    from app.services import db_backup

    dest = tmp_path / "thanos-doomed.db"
    with pytest.raises(FileNotFoundError):
        db_backup._copy_with_backup_api(tmp_path / "does-not-exist.db", dest)
    assert not dest.exists()
    assert not (tmp_path / "thanos-doomed.db.partial").exists()


# --- Locking invariants ------------------------------------------------


async def test_local_and_cloud_backups_share_one_lock():
    """The local backup path and the off-site cloud path both read and
    replace the one live SQLite file, so they must serialise against each
    other. Two separate lock objects would each look correct in isolation
    while still letting a scheduled cloud push snapshot a database that a
    local restore is concurrently swapping out."""
    from app.services import cloud_backup

    assert cloud_backup._operation_lock is db_backup_module.live_db_lock


async def test_restore_uses_the_unlocked_snapshot_helper():
    """`restore_from_file` is always called with `live_db_lock` already
    held (by `restore_backup` and by cloud_backup's restore). asyncio.Lock
    is not reentrant, so it must take its safety snapshot via
    `_run_backup_unlocked`; calling the public `run_backup` there hangs the
    request forever waiting on a lock the same task already owns.

    End-to-end coverage lives in test_admin.py; this pins the reason so the
    call cannot be "tidied" back to the public helper."""
    import inspect

    source = inspect.getsource(db_backup_module.restore_from_file)

    assert "_run_backup_unlocked(" in source
    assert "await run_backup(" not in source
