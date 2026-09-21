"""Automatic SQLite backup job.

This app deliberately keeps everything in one SQLite file (see
database.py's docstrings) since it's a single-operator/small-team tool - no
Postgres cluster to babysit. That trade-off only holds up if the one file is
easy to protect and easy to move, so this module gives both properties:

- **Daily automatic snapshots** (scheduled from services/scheduler.py),
  using SQLite's `VACUUM INTO` - a single atomic statement that produces a
  clean, consistent, single-file copy even while the app is live and being
  written to (SQLite's own locking handles the consistency; no need to stop
  the app first). On hosts whose SQLite is older than 3.27 that statement
  does not exist, so the online backup API is used instead - same
  guarantees, see `_copy_with_backup_api`. Old snapshots beyond `keep` are
  pruned automatically so this never grows unbounded.
- **A clear manual path to move the whole database to another machine**:
  either copy the freshest file under data/backups/ (or run
  `scripts/db_backup.sh` from the host - see README "Backing up / moving
  the database"), then drop it in as data/thanos.db on the new machine (or
  `scripts/db_restore.sh <file>`), and everything - tasks, folders, links,
  freeze history, users, audit log - comes with it, atomically, since it's
  all one file.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import structlog
from sqlalchemy import text

from app import database as db_module
from app.config import settings

log = structlog.get_logger()

# How long a snapshot will wait for a competing writer before giving up.
_BACKUP_TIMEOUT_SECONDS = 30

BACKUP_DIR = settings.logs_dir.parent / "backups"
FILENAME_PREFIX = "thanos-"
FILENAME_SUFFIX = ".db"

# Serialises every operation that reads or replaces the live SQLite file.
#
# Two independent code paths move this file around: the local backup/restore
# admin endpoints here, and the off-site push/restore in cloud_backup.py.
# They used to lock separately, which meant a scheduled cloud push could be
# midway through `snapshot_to()` when an admin's local restore disposed the
# connection pool and swapped the file out from under it - producing a
# torn "backup" that only fails when someone finally tries to restore it.
#
# cloud_backup.py aliases its own `_operation_lock` to this object so the
# two paths cannot drift apart again. asyncio.Lock is NOT reentrant, so the
# rule is: the public entrypoints below acquire it, and the low-level
# helpers (`snapshot_to`, `restore_from_file`) never do - that lets
# cloud_backup hold the lock across a whole push and still call them.
live_db_lock = asyncio.Lock()


@dataclass
class BackupResult:
    success: bool
    path: str | None = None
    error: str | None = None


def _is_sqlite() -> bool:
    return db_module.engine.url.drivername.startswith("sqlite")


def _live_db_path() -> Path:
    """The live SQLite file path the engine is actually bound to. Read from
    the engine's own URL (not `settings.database_url`) so this stays
    correct even when the engine is re-pointed at a different file after
    startup - e.g. the test suite swaps `db_module.engine` to an isolated
    per-test database without touching `settings.database_url`."""
    return Path(db_module.engine.url.database)


def list_backups() -> list[Path]:
    if not BACKUP_DIR.exists():
        return []
    return sorted(BACKUP_DIR.glob(f"{FILENAME_PREFIX}*{FILENAME_SUFFIX}"), reverse=True)


async def snapshot_to(dest: Path) -> BackupResult:
    """Write a consistent single-file copy of the live database to `dest`.

    This is the one place `VACUUM INTO` is issued. It's a single atomic
    statement that produces a clean, consistent copy even while the app is
    live and being written to, and - unlike `cp` - it never captures a
    torn page or leaves the caller needing the -wal/-shm sidecars to make
    sense of the result. That last property is what makes the output safe
    to drop straight into a tar archive and ship off the box.

    `dest` must be server-generated, never caller-supplied: SQLite has no
    bound-parameter form of `VACUUM INTO`, so the path is interpolated into
    the statement.

    On a host whose SQLite predates 3.27 this transparently falls back to
    the online backup API - see `_copy_with_backup_api`.
    """
    if not _is_sqlite():
        return BackupResult(success=True, path=None)

    try:
        _assert_safe_snapshot_dest(dest)
    except ValueError as exc:
        log.error("db_backup.unsafe_destination", error=str(exc), dest=str(dest))
        return BackupResult(success=False, error=str(exc))

    dest.parent.mkdir(parents=True, exist_ok=True)

    if supports_vacuum_into():
        sql_dest = dest.as_posix().replace("'", "''")
        try:
            async with db_module.engine.connect() as conn:
                await conn.execute(text(f"VACUUM INTO '{sql_dest}'"))
            return BackupResult(success=True, path=str(dest))
        except Exception as exc:  # noqa: BLE001 - a failed backup must not crash the app
            # Don't give up yet: fall through to the portable path below so
            # an unexpected VACUUM INTO failure still yields a backup.
            log.warning(
                "db_backup.vacuum_into_failed",
                error=str(exc),
                dest=str(dest),
                sqlite_version=sqlite3.sqlite_version,
            )
    else:
        log.info("db_backup.vacuum_into_unsupported", sqlite_version=sqlite3.sqlite_version)

    try:
        await asyncio.to_thread(_copy_with_backup_api, _live_db_path(), dest)
    except Exception as exc:  # noqa: BLE001 - a failed backup must not crash the app
        log.error("db_backup.snapshot_failed", error=str(exc), dest=str(dest))
        return BackupResult(success=False, error=str(exc))
    return BackupResult(success=True, path=str(dest))


def supports_vacuum_into() -> bool:
    """Whether the linked SQLite can run `VACUUM INTO` (added in 3.27.0,
    Feb 2019).

    Long-lived enterprise hosts routinely ship something older - RHEL 7's
    system SQLite is 3.7.17 - and there the statement is not merely
    unsupported, it is a *parse* error ('near "INTO": syntax error'), which
    is what made this look like a Thanos bug rather than a platform one.
    `sqlite3.sqlite_version_info` is the version of the very library
    aiosqlite runs on (both go through the stdlib module), so this check
    and the failure it guards can never disagree.
    """
    return sqlite3.sqlite_version_info >= (3, 27, 0)


def _copy_with_backup_api(src: Path, dest: Path) -> None:
    """Portable equivalent of `VACUUM INTO`, using SQLite's online backup
    API (`Connection.backup`, in Python's stdlib since 3.7 and supported by
    every SQLite this app could plausibly meet).

    Like `VACUUM INTO` it produces a single self-contained file that is
    consistent even though the app is live and writing - SQLite's own
    locking guarantees that - so the result is equally safe to tar up and
    ship off the box. The one thing it does not do is compact/defragment,
    which is a size difference, not a correctness one.

    Written to a `.partial` sibling and renamed into place only on success,
    so a crash or a full disk mid-copy can never leave a truncated file
    sitting in the backups directory looking like a usable snapshot.
    """
    # `sqlite3.connect` happily *creates* a missing file, so without this a
    # wrong/missing source path would produce a valid-looking but empty
    # snapshot - the worst possible failure mode for a backup.
    if not src.is_file() or src.stat().st_size == 0:
        raise FileNotFoundError(f"live database {src} is missing or empty; refusing to write an empty snapshot")

    partial = dest.with_name(dest.name + ".partial")
    partial.unlink(missing_ok=True)
    try:
        source = sqlite3.connect(str(src), timeout=_BACKUP_TIMEOUT_SECONDS)
        try:
            # Wait for a writer rather than failing instantly, exactly as
            # the live engine's connections do (see database.py).
            source.execute(f"PRAGMA busy_timeout={_BACKUP_TIMEOUT_SECONDS * 1000}")
            target = sqlite3.connect(str(partial), timeout=_BACKUP_TIMEOUT_SECONDS)
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()
        os.replace(partial, dest)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def _assert_safe_snapshot_dest(dest: Path) -> None:
    """Belt-and-braces guard on the one path that gets interpolated into
    SQL. Quoting is already handled, but this makes it structurally
    impossible for a future caller to route a user-controlled string in
    here: the destination has to be an ordinary absolute path, free of
    control characters, living under a directory this app owns.
    """
    if not dest.is_absolute():
        raise ValueError("snapshot destination must be an absolute path")
    text_dest = str(dest)
    if any(ch in text_dest for ch in ("\n", "\r", "\x00")):
        raise ValueError("snapshot destination contains control characters")

    resolved = dest.resolve()
    allowed_roots = [
        BACKUP_DIR.resolve(),
        settings.logs_dir.parent.resolve(),
        Path(tempfile.gettempdir()).resolve(),
    ]
    if not any(resolved == root or root in resolved.parents for root in allowed_roots):
        raise ValueError(f"snapshot destination {resolved} is outside the permitted backup directories")


def new_snapshot_path() -> Path:
    """A fresh, collision-proof snapshot filename in the backups dir."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    return BACKUP_DIR / f"{FILENAME_PREFIX}{stamp}{FILENAME_SUFFIX}"


async def _run_backup_unlocked(keep: int = 14) -> BackupResult:
    """`run_backup` without taking `live_db_lock`.

    Exists so callers that already hold the lock can still take a snapshot.
    `restore_from_file` is the one that matters: it takes a safety snapshot
    before overwriting the live database, and it is reached both from
    `restore_backup` (holds the lock) and from cloud_backup's restore
    (holds the same lock). asyncio.Lock is not reentrant, so calling the
    public `run_backup` from there deadlocks the request permanently.
    """
    if not _is_sqlite():
        return BackupResult(success=True, path=None)

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dest = new_snapshot_path()

    result = await snapshot_to(dest)
    if not result.success:
        log.error("db_backup.failed", error=result.error)
        return result
    log.info("db_backup.completed", path=str(dest))

    for stale in list_backups()[keep:]:
        try:
            stale.unlink()
        except OSError:
            pass

    return BackupResult(success=True, path=str(dest))


async def run_backup(keep: int = 14) -> BackupResult:
    """Snapshot the live DB to data/backups/ and prune anything past `keep`
    most-recent copies. No-op (success=True, path=None) on non-SQLite
    backends, since Postgres/etc. have their own dedicated backup tooling
    (pg_dump, managed snapshots, ...) that this app shouldn't reinvent.
    """
    async with live_db_lock:
        return await _run_backup_unlocked(keep)


async def restore_from_file(source: Path) -> BackupResult:
    """Swap `source` in as the live database file.

    Split out from `restore_backup` because there are two ways an admin can
    end up holding a database file they want to go live with: one taken on
    this machine (data/backups/), or one just pulled down from the bucket
    (services/cloud_backup.py) - the risky part, replacing the file the
    engine is bound to, is identical and must not be implemented twice.

    Callers are responsible for validating `source` first (it must be a
    file this app produced, not an arbitrary caller-supplied path), and for
    holding `live_db_lock` - this function deliberately does not take it,
    so it can be called from both restore paths, which already hold it.

    Safety measures:
    - The current live DB is snapshotted first, so a restore can itself
      always be undone.
    - The new database is staged next to the live one and moved into place
      with an **atomic rename**, never written over the live file in place.
      This is the critical detail: `engine.dispose()` cannot close
      connections that are currently *checked out*, and at least one always
      is - every authenticated request holds a session for its whole
      lifetime via the `get_current_user` dependency, including the very
      request performing the restore. Writing over the live file in place
      would leave those live connections attached to the same inode, now
      holding stale page caches and a stale WAL of a database that has been
      replaced underneath them - the textbook recipe for corruption and for
      "database is locked" errors that never clear. A rename gives the new
      database a fresh inode: the stale connections keep reading the old,
      now-unlinked file harmlessly until they are closed, and every new
      connection opens the replacement cleanly.
    - Stale WAL/SHM sidecars are removed and the pool is disposed again
      after the swap, so nothing replays write-ahead-log frames belonging to
      the database that was just replaced.
    """
    pre_restore = await _run_backup_unlocked(keep=14)
    if not pre_restore.success:
        return BackupResult(
            success=False,
            error=f"Aborted: could not take a safety snapshot of the current database first ({pre_restore.error}).",
        )

    live_path = _live_db_path()
    staged = live_path.with_name(live_path.name + ".restore-incoming")
    try:
        # Closes every idle pooled connection. Checked-out ones survive this
        # (see the docstring) - which is exactly why the swap below is a
        # rename rather than an overwrite.
        await db_module.engine.dispose()

        shutil.copy2(source, staged)
        os.replace(staged, live_path)

        for sidecar_suffix in ("-wal", "-shm"):
            sidecar = live_path.with_name(live_path.name + sidecar_suffix)
            sidecar.unlink(missing_ok=True)

        # Drop anything the pool opened against the old inode between the
        # first dispose and the rename.
        await db_module.engine.dispose()
        _prepare_restored_file(live_path)
        log.info("db_backup.restored", source=str(source), pre_restore_snapshot=pre_restore.path)
    except OSError as exc:
        staged.unlink(missing_ok=True)
        log.error("db_backup.restore_failed", error=str(exc))
        return BackupResult(success=False, error=str(exc))

    return BackupResult(success=True, path=str(source))


def _prepare_restored_file(live_path: Path) -> None:
    """Put the just-restored file into WAL mode using a single, exclusive
    connection before the app's pool touches it.

    A snapshot produced by `VACUUM INTO` is in SQLite's default
    rollback-journal mode, not WAL. Converting to WAL needs a brief
    exclusive lock, so leaving that job to the connection pool means
    several connections attempt the conversion simultaneously the moment
    traffic resumes - the losers of that race get "database is locked".
    Doing it once here, serially, means every pooled connection afterwards
    finds a database that is already in the mode it expects.

    Best-effort: the pool can still perform the conversion itself (and now
    waits for the lock rather than failing - see database.py), so a failure
    here is logged, not fatal.
    """
    try:
        with sqlite3.connect(live_path, timeout=30) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error as exc:
        log.warning("db_backup.restore_wal_switch_failed", error=str(exc))


async def restore_backup(filename: str) -> BackupResult:
    """Replace the live database with a previously-taken snapshot from
    data/backups/. Only ever called from an admin-only endpoint (see
    routers/admin.py) since this is unconditionally destructive to
    whatever's currently live.

    `filename` must exactly match one of `list_backups()`'s own results
    (never a caller-supplied path), so this can't be tricked into
    reading/overwriting an arbitrary file on disk. See `restore_from_file`
    for the rest of the safety story.
    """
    if not _is_sqlite():
        return BackupResult(success=False, error="Restore is only supported for the built-in SQLite database.")

    candidates = {p.name: p for p in list_backups()}
    source = candidates.get(filename)
    if source is None or not source.is_file():
        return BackupResult(success=False, error=f"Backup '{filename}' not found.")

    async with live_db_lock:
        return await restore_from_file(source)


async def delete_backup(filename: str) -> BackupResult:
    """Permanently remove one snapshot from data/backups/.

    Uses the same "must exactly match a name `list_backups()` itself
    produced" guard as `restore_backup` rather than trusting the caller's
    string, so this can never be pointed at an arbitrary path on disk. The
    live database is never touched - this only prunes the snapshot
    directory, which is what an admin reaching for a delete button wants
    (reclaiming space, or clearing out a snapshot taken from a known-bad
    state so nobody restores it by mistake).
    """
    if not _is_sqlite():
        return BackupResult(success=False, error="Backups are only managed for the built-in SQLite database.")

    candidates = {p.name: p for p in list_backups()}
    target = candidates.get(filename)
    if target is None or not target.is_file():
        return BackupResult(success=False, error=f"Backup '{filename}' not found.")

    try:
        target.unlink()
    except OSError as exc:
        log.error("db_backup.delete_failed", error=str(exc), filename=filename)
        return BackupResult(success=False, error=str(exc))

    log.info("db_backup.deleted", path=str(target))
    return BackupResult(success=True, path=str(target))
