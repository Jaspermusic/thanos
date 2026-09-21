"""Copy Notes and To-Do lists from one Thanos database into another.

Written for the server -> local migration: someone who has been using the
shared server wants their own notes and to-do lists available in the
lightweight `./run.sh start --local` install on their laptop.

Why a standalone script rather than a UI button: this reaches across two
databases that belong to two different deployments, which is not something
the running application should ever be able to do to itself. It is also a
rare, deliberate act that benefits from being run with `--dry-run` first
and read back before it is committed.

Design decisions worth knowing:

* **Copy, never move.** The source database is opened read-only. Nothing
  can be lost by running this, which is what makes it safe to re-run.
* **Idempotent.** Rows are matched on a natural key (title + creation
  timestamp) rather than on `id`, because the two databases allocate ids
  independently and the same note will not have the same id in both.
  Running this twice copies nothing the second time.
* **Team notes become personal.** A local install is single-user and has
  no sharing, so "shared with ATSEv2" has no meaning there. Keeping the
  original `team_id` would point at a team that does not exist in the
  destination - a broken foreign key and an invisible note.
* **Folder hierarchy is preserved** by remapping parent ids as folders are
  inserted, parents before children.

Usage:

    cd backend
    uv run python -m scripts.copy_notes_todos \\
        --source ../thanos_data/thanos.db \\
        --dest   ../thanos_data_local/thanos.db \\
        --dry-run

Drop `--dry-run` to actually write.
"""

from __future__ import annotations

import argparse
import asyncio
import sqlite3
from pathlib import Path

import aiosqlite

# Columns copied verbatim. Listed explicitly rather than `SELECT *` so that
# a column added to one database but not yet to the other produces a clear
# error here instead of a silent mismatch at INSERT time.
NOTE_COLUMNS = (
    "title",
    "content",
    "tags",
    "is_pinned",
    "table_data",
    "created_at",
    "updated_at",
)
FOLDER_COLUMNS = ("name", "color", "state", "position", "created_at")
ITEM_COLUMNS = (
    "title",
    "notes",
    "deadline",
    "done",
    "is_favorite",
    "position",
    "created_at",
    "updated_at",
)


class MigrationError(RuntimeError):
    """Raised for a condition the operator has to resolve, never for a bug."""


async def _open_ro(path: Path) -> aiosqlite.Connection:
    """Open a database strictly read-only.

    The source is very often a *live* server database. Read-only mode is
    what guarantees this script cannot damage it even if something below
    goes wrong, and SQLite's WAL support means the read sees a consistent
    snapshot without blocking the running application.
    """
    if not path.is_file():
        raise MigrationError(f"No database at {path}")
    return await aiosqlite.connect(f"file:{path}?mode=ro", uri=True)


async def _resolve_user_id(db: aiosqlite.Connection, username: str, label: str) -> int:
    async with db.execute("SELECT id FROM users WHERE username = ?", (username,)) as cur:
        row = await cur.fetchone()
    if row is None:
        async with db.execute("SELECT username FROM users ORDER BY id") as cur:
            known = [r[0] for r in await cur.fetchall()]
        raise MigrationError(
            f"No user {username!r} in the {label} database. Known users: {', '.join(known) or '(none)'}"
        )
    return int(row[0])


async def _assert_columns(db: aiosqlite.Connection, table: str, required: tuple[str, ...], label: str) -> None:
    """Fail loudly if a table is missing a column this script copies.

    The two databases are migrated independently, so one can genuinely be
    a schema version behind the other. Catching that here produces a
    sentence the operator can act on instead of an opaque SQL error.
    """
    async with db.execute(f"PRAGMA table_info({table})") as cur:
        present = {r[1] for r in await cur.fetchall()}
    missing = [c for c in required if c not in present]
    if missing:
        raise MigrationError(
            f"The {label} database's {table!r} table is missing: {', '.join(missing)}. "
            "Start that deployment once so it applies its pending schema migrations, then retry."
        )


async def _existing_keys(db: aiosqlite.Connection, sql: str, params: tuple) -> set[tuple]:
    async with db.execute(sql, params) as cur:
        return {tuple(row) for row in await cur.fetchall()}


async def copy_notes(
    src: aiosqlite.Connection,
    dst: aiosqlite.Connection,
    *,
    src_user_id: int,
    dst_user_id: int,
) -> tuple[int, int]:
    """Copy one user's notes. Returns ``(copied, skipped_as_duplicate)``."""
    cols = ", ".join(NOTE_COLUMNS)
    async with src.execute(
        f"SELECT {cols}, team_id FROM notes WHERE user_id = ? ORDER BY id",
        (src_user_id,),
    ) as cur:
        rows = await cur.fetchall()

    existing = await _existing_keys(
        dst,
        "SELECT title, created_at FROM notes WHERE user_id = ?",
        (dst_user_id,),
    )

    copied = skipped = 0
    placeholders = ", ".join("?" for _ in NOTE_COLUMNS)
    for row in rows:
        values = tuple(row[: len(NOTE_COLUMNS)])
        key = (values[0], values[NOTE_COLUMNS.index("created_at")])
        if key in existing:
            skipped += 1
            continue
        await dst.execute(
            f"INSERT INTO notes (user_id, team_id, {cols}) VALUES (?, NULL, {placeholders})",
            (dst_user_id, *values),
        )
        existing.add(key)
        copied += 1
    return copied, skipped


async def copy_todos(
    src: aiosqlite.Connection,
    dst: aiosqlite.Connection,
    *,
    src_user_id: int,
    dst_user_id: int,
) -> tuple[int, int, int, int]:
    """Copy one user's to-do folders and their items.

    Returns ``(folders_copied, folders_skipped, items_copied, items_skipped)``.
    """
    folder_cols = ", ".join(FOLDER_COLUMNS)
    async with src.execute(
        f"SELECT id, parent_id, {folder_cols} FROM todo_folders WHERE user_id = ? ORDER BY id",
        (src_user_id,),
    ) as cur:
        src_folders = await cur.fetchall()

    existing_folders = await _existing_keys(
        dst,
        "SELECT name, created_at FROM todo_folders WHERE user_id = ?",
        (dst_user_id,),
    )
    # A folder that already exists is not re-inserted, but its id still has
    # to be mapped so that its children and items attach to the copy that
    # is already there rather than being orphaned or duplicated.
    async with dst.execute(
        "SELECT id, name, created_at FROM todo_folders WHERE user_id = ?",
        (dst_user_id,),
    ) as cur:
        dst_by_key = {(r[1], r[2]): int(r[0]) for r in await cur.fetchall()}

    id_map: dict[int, int] = {}
    counts = {"copied": 0, "skipped": 0}
    placeholders = ", ".join("?" for _ in FOLDER_COLUMNS)
    by_src_id = {int(r[0]): r for r in src_folders}

    async def ensure_folder(src_id: int, chain: frozenset[int]) -> int:
        """Insert one folder (and its ancestors first), returning its new id.

        Recursive because a folder cannot be inserted before its parent
        exists in the destination. `chain` carries the ids currently being
        resolved so a parent cycle - impossible through the UI, but not
        impossible in a damaged database - re-roots instead of recursing
        forever.
        """
        if src_id in id_map:
            return id_map[src_id]

        row = by_src_id[src_id]
        src_parent = row[1]
        parent: int | None = None
        if src_parent is not None:
            src_parent = int(src_parent)
            # A parent that belongs to another user, no longer exists, or
            # would close a cycle: re-root the folder rather than drop it,
            # because losing a folder silently also loses its to-dos.
            if src_parent in by_src_id and src_parent not in chain:
                parent = await ensure_folder(src_parent, chain | {src_id})

        values = tuple(row[2:])
        key = (values[0], values[FOLDER_COLUMNS.index("created_at")])
        if key in existing_folders:
            id_map[src_id] = dst_by_key[key]
            counts["skipped"] += 1
            return id_map[src_id]

        cursor = await dst.execute(
            f"INSERT INTO todo_folders (user_id, parent_id, {folder_cols}) VALUES (?, ?, {placeholders})",
            (dst_user_id, parent, *values),
        )
        new_id = int(cursor.lastrowid)
        id_map[src_id] = new_id
        existing_folders.add(key)
        dst_by_key[key] = new_id
        counts["copied"] += 1
        return new_id

    for src_id in by_src_id:
        await ensure_folder(src_id, frozenset())

    folders_copied, folders_skipped = counts["copied"], counts["skipped"]

    if not id_map:
        return folders_copied, folders_skipped, 0, 0

    item_cols = ", ".join(ITEM_COLUMNS)
    marks = ", ".join("?" for _ in id_map)
    async with src.execute(
        f"SELECT folder_id, {item_cols} FROM todo_items WHERE folder_id IN ({marks}) ORDER BY id",
        tuple(id_map),
    ) as cur:
        src_items = await cur.fetchall()

    dst_marks = ", ".join("?" for _ in id_map)
    existing_items = await _existing_keys(
        dst,
        f"SELECT folder_id, title, created_at FROM todo_items WHERE folder_id IN ({dst_marks})",
        tuple(id_map.values()),
    )

    items_copied = items_skipped = 0
    item_placeholders = ", ".join("?" for _ in ITEM_COLUMNS)
    for row in src_items:
        dst_folder = id_map[int(row[0])]
        values = tuple(row[1:])
        key = (dst_folder, values[0], values[ITEM_COLUMNS.index("created_at")])
        if key in existing_items:
            items_skipped += 1
            continue
        await dst.execute(
            f"INSERT INTO todo_items (folder_id, {item_cols}) VALUES (?, {item_placeholders})",
            (dst_folder, *values),
        )
        existing_items.add(key)
        items_copied += 1

    return folders_copied, folders_skipped, items_copied, items_skipped


async def run(args: argparse.Namespace) -> int:
    src_path, dst_path = Path(args.source).resolve(), Path(args.dest).resolve()
    if src_path == dst_path:
        raise MigrationError("Source and destination are the same database.")

    src = await _open_ro(src_path)
    if not dst_path.is_file():
        raise MigrationError(
            f"No database at {dst_path}. Start the destination deployment once so it creates and migrates its schema."
        )
    dst = await aiosqlite.connect(dst_path)
    try:
        # Foreign keys are off by default in SQLite; turning them on means a
        # mistake in the id remapping fails here rather than producing rows
        # the application will later trip over.
        await dst.execute("PRAGMA foreign_keys = ON")

        for db, label in ((src, "source"), (dst, "destination")):
            await _assert_columns(db, "notes", (*NOTE_COLUMNS, "user_id", "team_id"), label)
            await _assert_columns(db, "todo_folders", (*FOLDER_COLUMNS, "user_id", "parent_id"), label)
            await _assert_columns(db, "todo_items", (*ITEM_COLUMNS, "folder_id"), label)

        src_user_id = await _resolve_user_id(src, args.source_user, "source")
        dst_user_id = await _resolve_user_id(dst, args.dest_user, "destination")

        print(f"source      : {src_path}  (user {args.source_user} = id {src_user_id})")
        print(f"destination : {dst_path}  (user {args.dest_user} = id {dst_user_id})")
        print()

        notes_copied, notes_skipped = await copy_notes(src, dst, src_user_id=src_user_id, dst_user_id=dst_user_id)
        f_copied, f_skipped, i_copied, i_skipped = await copy_todos(
            src, dst, src_user_id=src_user_id, dst_user_id=dst_user_id
        )

        print(f"notes         : {notes_copied} copied, {notes_skipped} already present")
        print(f"to-do folders : {f_copied} copied, {f_skipped} already present")
        print(f"to-do items   : {i_copied} copied, {i_skipped} already present")

        if args.dry_run:
            await dst.rollback()
            print("\nDRY RUN - nothing was written. Re-run without --dry-run to apply.")
        else:
            await dst.commit()
            print("\nDone. Refresh the destination app in your browser to see them.")
        return 0
    except sqlite3.Error as exc:
        await dst.rollback()
        raise MigrationError(f"Database error, nothing was written: {exc}") from exc
    finally:
        await src.close()
        await dst.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Copy Notes and To-Do lists between two Thanos databases.",
        epilog="The source is opened read-only and is never modified.",
    )
    parser.add_argument("--source", required=True, help="Path to the database to copy FROM (opened read-only)")
    parser.add_argument("--dest", required=True, help="Path to the database to copy INTO")
    parser.add_argument("--source-user", default="admin", help="Username whose data is copied (default: admin)")
    parser.add_argument("--dest-user", default="admin", help="Username the data is copied to (default: admin)")
    parser.add_argument("--dry-run", action="store_true", help="Report what would be copied, then roll back")
    args = parser.parse_args(argv)

    try:
        return asyncio.run(run(args))
    except MigrationError as exc:
        print(f"error: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
