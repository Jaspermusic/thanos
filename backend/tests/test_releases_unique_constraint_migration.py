"""Regression coverage for the releases (app_id, name) uniqueness
migration (`database._migrate_releases_unique_constraint`).

Release rows were created with a check-then-insert and nothing at the
database level stopped two concurrent requests both passing the check, so
an older install can be carrying duplicate release rows with its tasks
split between the copies. The migration has to merge those - re-homing the
tasks onto the surviving row - before it can create the unique index, and
it must be safe to run repeatedly.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from app.database import _migrate_releases_unique_constraint

pytestmark = pytest.mark.asyncio


async def _legacy_schema(conn) -> None:
    await conn.execute(
        text(
            """
            CREATE TABLE releases (
                id INTEGER NOT NULL,
                app_id INTEGER NOT NULL,
                name VARCHAR(128) NOT NULL,
                PRIMARY KEY (id)
            )
            """
        )
    )
    await conn.execute(
        text(
            """
            CREATE TABLE tasks (
                id INTEGER NOT NULL,
                release_id INTEGER NOT NULL,
                title VARCHAR(255) NOT NULL,
                PRIMARY KEY (id)
            )
            """
        )
    )


async def test_duplicate_releases_are_merged_and_their_tasks_re_homed(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'legacy.db'}", future=True)

    async with engine.begin() as conn:
        await _legacy_schema(conn)
        # Two rows for the same release under the same app - exactly what
        # the missing constraint allowed - each holding one task.
        await conn.execute(text("INSERT INTO releases (id, app_id, name) VALUES (1, 7, 'R14'), (2, 7, 'R14')"))
        # ...plus a genuinely different release that must be left alone.
        await conn.execute(text("INSERT INTO releases (id, app_id, name) VALUES (3, 7, 'R15')"))
        await conn.execute(
            text("INSERT INTO tasks (id, release_id, title) VALUES (1, 1, 'first'), (2, 2, 'second'), (3, 3, 'other')")
        )

    async with engine.begin() as conn:
        await _migrate_releases_unique_constraint(conn)

    async with engine.begin() as conn:
        releases = (await conn.execute(text("SELECT id, app_id, name FROM releases ORDER BY id"))).fetchall()
        assert releases == [(1, 7, "R14"), (3, 7, "R15")]

        # No task may be orphaned by the merge - the whole point is that
        # nobody loses work they can see on the calendar.
        tasks = (await conn.execute(text("SELECT id, release_id FROM tasks ORDER BY id"))).fetchall()
        assert tasks == [(1, 1), (2, 1), (3, 3)]

        index_sql = await conn.scalar(
            text("SELECT sql FROM sqlite_master WHERE type='index' AND name='uq_releases_app_name'")
        )
        assert index_sql is not None and "UNIQUE" in index_sql.upper()

    # The index must actually prevent the duplicate from coming back.
    async with engine.begin() as conn:
        with pytest.raises(IntegrityError):
            await conn.execute(text("INSERT INTO releases (id, app_id, name) VALUES (9, 7, 'R14')"))

    await engine.dispose()


async def test_migration_is_idempotent_and_safe_on_clean_installs(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'clean.db'}", future=True)

    # No releases table at all (a brand-new database): must be a no-op
    # rather than an error, since init_db runs this on every startup.
    async with engine.begin() as conn:
        await _migrate_releases_unique_constraint(conn)

    async with engine.begin() as conn:
        await _legacy_schema(conn)
        await conn.execute(text("INSERT INTO releases (id, app_id, name) VALUES (1, 1, 'R1')"))

    for _ in range(3):
        async with engine.begin() as conn:
            await _migrate_releases_unique_constraint(conn)

    async with engine.begin() as conn:
        assert (await conn.execute(text("SELECT COUNT(*) FROM releases"))).scalar_one() == 1

    await engine.dispose()
