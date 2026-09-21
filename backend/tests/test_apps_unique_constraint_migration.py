"""Regression coverage for the apps.name uniqueness migration
(`database._migrate_apps_unique_constraint`): older installs had a
site-wide UNIQUE index on `apps.name`, which is what caused "I can only
add tasks under the first application" - the second team's task creation
would 409 because the first team already owned that app name globally.
This confirms an existing database carrying the old index gets upgraded
in place to the new (name, team_id) composite unique index, with no data
loss and full backward read-compatibility.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.database import _migrate_apps_unique_constraint

pytestmark = pytest.mark.asyncio


async def test_old_globally_unique_index_is_replaced_with_a_per_team_composite_index(tmp_path):
    db_path = tmp_path / "legacy.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", future=True)

    async with engine.begin() as conn:
        # Recreate the pre-migration schema: apps.name globally UNIQUE.
        await conn.execute(
            text(
                """
                CREATE TABLE apps (
                    id INTEGER NOT NULL,
                    name VARCHAR(128) NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    team_id INTEGER,
                    PRIMARY KEY (id)
                )
                """
            )
        )
        await conn.execute(text("CREATE UNIQUE INDEX ix_apps_name ON apps (name)"))
        await conn.execute(text("INSERT INTO apps (id, name, description, team_id) VALUES (1, 'General', '', 10)"))

    async with engine.begin() as conn:
        await _migrate_apps_unique_constraint(conn)

    async with engine.begin() as conn:
        # Old data survived the migration untouched.
        rows = (await conn.execute(text("SELECT id, name, team_id FROM apps"))).fetchall()
        assert rows == [(1, "General", 10)]

        # The old site-wide unique index is gone...
        old_index_sql = await conn.scalar(
            text("SELECT sql FROM sqlite_master WHERE type='index' AND name='ix_apps_name'")
        )
        assert old_index_sql is not None and "UNIQUE" not in old_index_sql.upper()

        # ...and a second team can now claim the same app name that a
        # different team already has, which is exactly what used to 409.
        await conn.execute(text("INSERT INTO apps (id, name, description, team_id) VALUES (2, 'General', '', 20)"))
        rows_after = (await conn.execute(text("SELECT id, name, team_id FROM apps ORDER BY id"))).fetchall()
        assert rows_after == [(1, "General", 10), (2, "General", 20)]

    # But the SAME team still can't have two apps sharing one name - checked
    # in its own connection/transaction so the expected IntegrityError here
    # can't roll back the assertions already committed above.
    async with engine.connect() as conn:
        with pytest.raises(Exception):  # noqa: B017,PT011 - sqlite raises a driver-specific IntegrityError
            await conn.execute(text("INSERT INTO apps (id, name, description, team_id) VALUES (3, 'General', '', 10)"))

    await engine.dispose()
