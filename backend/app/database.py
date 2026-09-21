"""Async SQLAlchemy engine/session setup."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import AsyncGenerator

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import settings
from app.environment_defaults import DEFAULT_ENVIRONMENT_TAGS


class Base(DeclarativeBase):
    pass


engine = create_async_engine(
    settings.database_url,
    echo=False,
    future=True,
    # WAL mode (enabled below) lets many concurrent readers proceed while a
    # single writer commits, so the connection pool is the next thing that
    # would bottleneck a 40-50 person team all hitting the calendar/tasks
    # endpoints at once - the SQLAlchemy default of 5 pooled connections is
    # tuned for a beefy Postgres server, not this. Ignored for the
    # in-memory `:memory:` URL some tests/tools use, since pool sizing is
    # meaningless there (StaticPool is used automatically instead).
    pool_size=20,
    max_overflow=20,
    pool_timeout=30,
)
SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@event.listens_for(engine.sync_engine, "connect")
def _sqlite_enable_foreign_keys(dbapi_connection, _connection_record) -> None:
    if settings.database_url.startswith("sqlite"):
        cursor = dbapi_connection.cursor()
        # `busy_timeout` MUST be set before anything that can contend for a
        # lock. Without it a connection that can't immediately get the lock
        # it needs fails instantly with "database is locked" instead of
        # waiting and retrying. That matters most for the very next
        # statement: switching a database that isn't in WAL mode yet *into*
        # WAL requires a brief exclusive lock, and a freshly restored file
        # (VACUUM INTO output is in rollback-journal mode) gets several
        # connections opening at once, all trying to do that conversion.
        # Whichever ones lost that race used to 500 - the setting that was
        # supposed to prevent exactly this hadn't been applied yet.
        cursor.execute("PRAGMA busy_timeout=10000")
        cursor.execute("PRAGMA foreign_keys=ON")
        # WAL lets readers keep working while a writer is mid-transaction
        # (the default rollback-journal mode locks the whole DB file on any
        # write) - with 40-50 people hitting this at once, that's the
        # difference between the odd request waiting a few ms and everyone
        # else getting "database is locked" 500s.
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        # Speed tuning for a small-to-medium multi-tenant SQLite file that
        # comfortably fits in RAM: a larger page cache avoids re-reading
        # hot pages (teams/apps/tasks/audit_log) from disk on every request,
        # `mmap_size` lets SQLite read pages straight out of the page cache
        # via memory-mapped I/O instead of syscalls, and `temp_store=MEMORY`
        # keeps ORDER BY/GROUP BY scratch space (e.g. the calendar range
        # query's ORDER BY due_date, position) off disk entirely. None of
        # this trades away durability - WAL + synchronous=NORMAL above is
        # what actually governs crash-safety, this just governs read speed.
        cursor.execute("PRAGMA cache_size=-64000")  # ~64MB page cache (negative = KB)
        cursor.execute("PRAGMA mmap_size=268435456")  # 256MB memory-mapped I/O
        cursor.execute("PRAGMA temp_store=MEMORY")
        cursor.close()


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with SessionLocal() as session:
        yield session


async def _add_missing_columns(conn: AsyncConnection) -> None:
    """Tiny, SQLite-specific "poor man's migration": for every mapped table
    that already exists, diff its live columns against the ORM model and
    `ALTER TABLE ... ADD COLUMN` anything missing.

    This project deliberately skips Alembic (see init_db docstring) - fine
    for `create_all` on a brand-new table, but it does nothing for a table
    that already exists with an older shape (e.g. adding `TodoFolder.state`
    to a DB that predates that field). Without this, an existing on-disk
    thanos.db from before a schema change would 500 on first read instead of
    just picking up the new column with its default. Only additive column
    changes are handled - renames/drops still need a real migration path,
    but those are rare for this app's append-mostly schema evolution so far.
    """
    if not settings.database_url.startswith("sqlite"):
        return

    for table in Base.metadata.sorted_tables:
        result = await conn.execute(text(f'PRAGMA table_info("{table.name}")'))
        existing_cols = {row[1] for row in result.fetchall()}
        if not existing_cols:
            continue
        for column in table.columns:
            if column.name in existing_cols:
                continue
            col_type = column.type.compile(dialect=conn.dialect)
            default_clause = ""
            if column.default is not None and column.default.is_scalar:
                default_val = column.default.arg
                if isinstance(default_val, bool):
                    default_clause = f" DEFAULT {1 if default_val else 0}"
                elif isinstance(default_val, (int, float)):
                    default_clause = f" DEFAULT {default_val}"
                elif isinstance(default_val, str):
                    # Escape embedded single quotes so a model default like "it's"
                    # doesn't produce invalid SQL (`DEFAULT 'it's'`).
                    escaped = default_val.replace("'", "''")
                    default_clause = f" DEFAULT '{escaped}'"
            await conn.execute(
                text(f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {col_type}{default_clause}')
            )
            await _backfill_new_column(conn, table.name, column.name)


async def _backfill_new_column(conn: AsyncConnection, table_name: str, column_name: str) -> None:
    """One-time seeding for columns that cannot simply default to empty.

    This runs exactly once - immediately after the ALTER TABLE that created
    the column - and never again. That distinction matters: doing the same
    work lazily on every read cannot tell "this row predates the column"
    apart from "something deliberately cleared this value", and would keep
    resurrecting a value the application just reset.
    """
    if (table_name, column_name) == ("execution_logs", "finished_at"):
        # Every row that exists at the moment this column is added is, by
        # definition, a completed run: migrations run during startup, before
        # anything can be executing. Leaving them NULL would mean "still
        # running" forever, which would hide the entire run history from the
        # admin usage report and make the retention job skip it.
        #
        # The finish time was never recorded, so reconstruct it from the two
        # things that were. `duration_s` is a float; SQLite's `datetime()`
        # takes whole seconds, and sub-second precision on a historical
        # record is not worth a more elaborate expression.
        await conn.execute(
            text(
                "UPDATE execution_logs "
                "SET finished_at = datetime(started_at, '+' || CAST(COALESCE(duration_s, 0) AS INTEGER) || ' seconds') "
                "WHERE finished_at IS NULL"
            )
        )
        return

    if (table_name, column_name) == ("cloud_backup_state", "claimed_uri"):
        # A deployment that has already pushed successfully plainly owns its
        # destination, and must not be locked out of its own bucket by the
        # first-push railguard introduced alongside this column.
        await conn.execute(
            text(
                "UPDATE cloud_backup_state SET claimed_uri = bucket_uri "
                "WHERE last_success_at IS NOT NULL AND bucket_uri != ''"
            )
        )
        return

    if (table_name, column_name) == ("user_sync_state", "shared_folder"):
        # Freeze every existing row's shared-bucket folder at the value the
        # old, always-recomputed-from-username scheme would have produced
        # today - so this migration itself doesn't move anyone's archives,
        # only stops a *later* username change from doing so. Deferred
        # import: avoids a module-load-time cycle with services/user_sync.py,
        # which imports `Base` from this module.
        from app.services.user_sync import user_folder

        rows = (await conn.execute(text("SELECT user_id FROM user_sync_state WHERE shared_folder = ''"))).fetchall()
        for (user_id,) in rows:
            username = await conn.scalar(text("SELECT username FROM users WHERE id = :id"), {"id": user_id})
            if username is None:
                continue
            await conn.execute(
                text("UPDATE user_sync_state SET shared_folder = :folder WHERE user_id = :id"),
                {"folder": user_folder(user_id, username), "id": user_id},
            )


async def _migrate_environment_tags_table(conn: AsyncConnection) -> None:
    if not settings.database_url.startswith("sqlite"):
        return

    table_sql = await conn.scalar(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='environment_tags'"))
    if not table_sql:
        return

    count = await conn.scalar(text("SELECT COUNT(*) FROM environment_tags"))
    if count:
        return

    for tag in DEFAULT_ENVIRONMENT_TAGS:
        await conn.execute(
            text(
                """
                INSERT INTO environment_tags (name, color, position, created_at)
                VALUES (:name, :color, :position, CURRENT_TIMESTAMP)
                """
            ),
            tag,
        )


async def _drop_removed_link_tables(conn: AsyncConnection) -> None:
    """The Links feature (bookmark graph) was removed entirely - drop its
    legacy tables from any existing on-disk database so old installs end up
    with the same clean schema as a fresh one. No-op once already dropped."""
    if not settings.database_url.startswith("sqlite"):
        return
    await conn.execute(text("DROP TABLE IF EXISTS link_entries"))
    await conn.execute(text("DROP TABLE IF EXISTS link_categories"))


async def _migrate_todo_folder_tree_schema(conn: AsyncConnection) -> None:
    if not settings.database_url.startswith("sqlite"):
        return

    table_sql = await conn.scalar(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='todo_folders'"))
    if not table_sql:
        return

    column_rows = await conn.execute(text('PRAGMA table_info("todo_folders")'))
    column_names = {row[1] for row in column_rows.fetchall()}
    fk_rows = await conn.execute(text('PRAGMA foreign_key_list("todo_folders")'))
    foreign_keys = fk_rows.fetchall()
    index_rows = await conn.execute(text('PRAGMA index_list("todo_folders")'))
    index_names = {row[1] for row in index_rows.fetchall()}

    needs_rebuild = "parent_id" not in column_names or not any(row[3] == "parent_id" for row in foreign_keys)
    if needs_rebuild:
        await conn.execute(text("PRAGMA foreign_keys=OFF"))
        await conn.execute(text("DROP TABLE IF EXISTS todo_folders__new"))
        await conn.execute(
            text(
                """
                CREATE TABLE todo_folders__new (
                    id INTEGER NOT NULL PRIMARY KEY,
                    parent_id INTEGER REFERENCES todo_folders(id) ON DELETE CASCADE,
                    name VARCHAR(255) NOT NULL,
                    color VARCHAR(32) NOT NULL DEFAULT '',
                    state VARCHAR(32) NOT NULL DEFAULT 'active',
                    position INTEGER NOT NULL DEFAULT 0,
                    created_at DATETIME NOT NULL
                )
                """
            )
        )
        parent_select = "parent_id" if "parent_id" in column_names else "NULL AS parent_id"
        await conn.execute(
            text(
                f"""
                INSERT INTO todo_folders__new (id, parent_id, name, color, state, position, created_at)
                SELECT id,
                       {parent_select},
                       name,
                       COALESCE(color, ''),
                       COALESCE(state, 'active'),
                       COALESCE(position, 0),
                       created_at
                FROM todo_folders
                """
            )
        )
        await conn.execute(text("DROP TABLE todo_folders"))
        await conn.execute(text("ALTER TABLE todo_folders__new RENAME TO todo_folders"))
        await conn.execute(text("PRAGMA foreign_keys=ON"))
        index_names.clear()

    if "ix_todo_folders_parent_id" not in index_names:
        await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_todo_folders_parent_id ON todo_folders (parent_id)"))
    if "ix_todo_folders_parent_position" not in index_names:
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_todo_folders_parent_position ON todo_folders (parent_id, position)")
        )
    await conn.execute(text("UPDATE todo_folders SET parent_id = NULL WHERE parent_id IS NOT NULL"))


async def _migrate_script_schedules_table(conn: AsyncConnection) -> None:
    if not settings.database_url.startswith("sqlite"):
        return

    table_sql = await conn.scalar(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='script_schedules'"))
    if not table_sql:
        return

    await conn.execute(
        text("CREATE INDEX IF NOT EXISTS ix_script_schedules_script_name ON script_schedules (script_name)")
    )
    await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_script_schedules_enabled ON script_schedules (enabled)"))


async def _migrate_task_positions(conn: AsyncConnection) -> None:
    if not settings.database_url.startswith("sqlite"):
        return

    table_sql = await conn.scalar(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='tasks'"))
    if not table_sql:
        return

    await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tasks_due_date_position ON tasks (due_date, position)"))
    result = await conn.execute(
        text(
            """
            SELECT id, due_date, position
            FROM tasks
            ORDER BY
                CASE WHEN due_date IS NULL THEN 1 ELSE 0 END,
                due_date,
                position,
                id
            """
        )
    )
    rows = result.fetchall()
    grouped: dict[str | None, list[tuple[int, int]]] = defaultdict(list)
    for row in rows:
        grouped[row[1]].append((row[0], row[2] or 0))

    for _due_date, items in grouped.items():
        for index, (task_id, current_position) in enumerate(items):
            if current_position != index:
                await conn.execute(
                    text("UPDATE tasks SET position = :position WHERE id = :task_id"),
                    {"position": index, "task_id": task_id},
                )


async def _migrate_missing_indexes(conn: AsyncConnection) -> None:
    """`Base.metadata.create_all` only creates indexes for brand-new tables -
    it never retrofits an index onto a column of a table that already
    exists. These were all added after their tables were already live on
    real installs (audit log filtering/ordering, the releases->tasks and
    apps->releases joins, script execution history lookups, and the team
    notes lookup), so they need an explicit backfill here. All are cheap, additive, and idempotent
    (`IF NOT EXISTS`) - safe to run on every startup."""
    if not settings.database_url.startswith("sqlite"):
        return

    index_specs = [
        ("ix_audit_log_timestamp", "audit_log", "timestamp"),
        ("ix_audit_log_actor", "audit_log", "actor"),
        ("ix_audit_log_target", "audit_log", "target"),
        ("ix_releases_app_id", "releases", "app_id"),
        ("ix_tasks_release_id", "tasks", "release_id"),
        ("ix_execution_logs_script_id", "execution_logs", "script_id"),
        ("ix_execution_logs_script_name", "execution_logs", "script_name"),
        ("ix_execution_logs_started_at", "execution_logs", "started_at"),
        ("ix_notes_team_id", "notes", "team_id"),
        ("ix_notes_user_id", "notes", "user_id"),
        ("ix_todo_folders_user_id", "todo_folders", "user_id"),
    ]
    for index_name, table_name, column_name in index_specs:
        table_sql = await conn.scalar(
            text("SELECT sql FROM sqlite_master WHERE type='table' AND name=:t"), {"t": table_name}
        )
        if not table_sql:
            continue
        await conn.execute(text(f'CREATE INDEX IF NOT EXISTS "{index_name}" ON "{table_name}" ("{column_name}")'))

    # --- Composite / covering indexes for hot query patterns ---

    # The calendar freeze-range query (`WHERE end_at >= :start AND start_at <= :end ORDER BY start_at`)
    # needs a composite index so it can range-scan instead of full-table-scanning 183+ rows that
    # grow with every SNOW sync cycle.
    if await conn.scalar(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='freeze_windows'")):
        await conn.execute(
            text('CREATE INDEX IF NOT EXISTS "ix_freeze_windows_end_start" ON "freeze_windows" ("end_at", "start_at")')
        )

    # The audit page sorts by (timestamp DESC, id DESC). A composite index on those two columns
    # looks tempting but is provably redundant: every SQLite non-unique index already carries the
    # rowid as its trailing key, so scanning `ix_audit_log_timestamp` in reverse yields exactly
    # (timestamp DESC, rowid DESC) — and `id` *is* the rowid here. EXPLAIN QUERY PLAN confirms the
    # planner picks the single-column index and never the composite one. Drop it if an earlier
    # version created it, so we stop paying its write cost on every audit insert.
    await conn.execute(text('DROP INDEX IF EXISTS "ix_audit_log_ts_id_desc"'))

    # FK columns used by `selectinload` (`WHERE recurring_task_id IN (...)`) — without these,
    # every eager-load of rules/overrides for a recurring task is a sequential scan.
    if await conn.scalar(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='recurrence_rules'")):
        await conn.execute(
            text(
                'CREATE INDEX IF NOT EXISTS "ix_recurrence_rules_recurring_task_id"'
                ' ON "recurrence_rules" ("recurring_task_id")'
            )
        )
    if await conn.scalar(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='occurrence_overrides'")):
        await conn.execute(
            text(
                'CREATE INDEX IF NOT EXISTS "ix_occurrence_overrides_recurring_task_id"'
                ' ON "occurrence_overrides" ("recurring_task_id")'
            )
        )

    # `ScriptParam.script_id` is the FK used by `selectinload(ScriptEntry.params)` on every
    # script list/detail endpoint. Without an index, loading params for N scripts is N seq-scans.
    if await conn.scalar(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='script_params'")):
        await conn.execute(
            text('CREATE INDEX IF NOT EXISTS "ix_script_params_script_id" ON "script_params" ("script_id")')
        )

    # `ExecutionLog.task_ref` is filtered when looking up runs attached to a task
    # (`WHERE task_ref = :ref ORDER BY started_at DESC`). Without this, every such query
    # full-scans a table that grows with every script run.
    if await conn.scalar(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='execution_logs'")):
        await conn.execute(
            text('CREATE INDEX IF NOT EXISTS "ix_execution_logs_task_ref" ON "execution_logs" ("task_ref")')
        )

    # `TodoItem.folder_id` is declared with `index=True` on the model, so new installs get it
    # from `create_all`. But `create_all` never retrofits indexes onto tables that already exist,
    # and `_add_missing_columns` only handles columns - so any install that predates this column
    # having `index=True` is missing it. Every folder-contents load and the reorder endpoint
    # filter on this column.
    if await conn.scalar(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='todo_items'")):
        await conn.execute(text('CREATE INDEX IF NOT EXISTS "ix_todo_items_folder_id" ON "todo_items" ("folder_id")'))

    # --- Generic catch-all: reconcile any `index=True` column on an existing table ---
    # The explicit list above covers historically-missing indexes with clear intent, but
    # a future contributor who adds `index=True` to a column won't know to duplicate it
    # here. This loop picks up anything the explicit list missed by comparing the ORM
    # metadata against the live schema. `CREATE INDEX IF NOT EXISTS` makes it idempotent.
    for table in Base.metadata.sorted_tables:
        table_exists = await conn.scalar(
            text("SELECT sql FROM sqlite_master WHERE type='table' AND name=:t"), {"t": table.name}
        )
        if not table_exists:
            continue
        for column in table.columns:
            if not getattr(column, "index", False):
                continue
            # SQLAlchemy names auto-generated single-column indexes `ix_<table>_<col>`.
            expected_name = f"ix_{table.name}_{column.name}"
            await conn.execute(
                text(f'CREATE INDEX IF NOT EXISTS "{expected_name}" ON "{table.name}" ("{column.name}")')
            )


def _slugify_team_key(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "team"


async def _migrate_apps_unique_constraint(conn: AsyncConnection) -> None:
    """Older installs have a site-wide UNIQUE index on `apps.name`, which
    predates the multi-team feature: whichever team first created a task
    under a shared name (most commonly the "General"/"Adhoc" holding app
    used for one-off tasks) permanently "owned" that name, and every other
    team's task creation would fail with a 409. `AppEntity` now declares a
    composite unique constraint on (name, team_id) instead - this backfills
    that onto any database still carrying the old single-column index."""
    if not settings.database_url.startswith("sqlite"):
        return

    apps_table_sql = await conn.scalar(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='apps'"))
    if not apps_table_sql:
        return

    old_index_sql = await conn.scalar(text("SELECT sql FROM sqlite_master WHERE type='index' AND name='ix_apps_name'"))
    if old_index_sql and "UNIQUE" in old_index_sql.upper():
        await conn.execute(text("DROP INDEX ix_apps_name"))
        await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_apps_name ON apps (name)"))

    await conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_apps_name_team ON apps (name, team_id)"))


async def _migrate_releases_unique_constraint(conn: AsyncConnection) -> None:
    """Give `releases` the (app_id, name) unique index the model now
    declares, merging any duplicates an older install already accumulated.

    Duplicates were possible because release rows were created with a
    check-then-insert and nothing at the database level stopped two
    concurrent requests both winning the check. The visible symptom is one
    release appearing twice in the calendar with its tasks split between
    the copies - so the fix has to re-home those tasks onto the surviving
    row before the index can be created, rather than just failing."""
    if not settings.database_url.startswith("sqlite"):
        return

    releases_table_sql = await conn.scalar(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='releases'"))
    if not releases_table_sql:
        return

    duplicates = await conn.execute(
        text(
            """
            SELECT app_id, name, MIN(id) AS keep_id
            FROM releases
            GROUP BY app_id, name
            HAVING COUNT(*) > 1
            """
        )
    )
    for app_id, name, keep_id in duplicates.fetchall():
        params = {"app_id": app_id, "name": name, "keep_id": keep_id}
        await conn.execute(
            text(
                """
                UPDATE tasks SET release_id = :keep_id
                WHERE release_id IN (
                    SELECT id FROM releases WHERE app_id = :app_id AND name = :name AND id != :keep_id
                )
                """
            ),
            params,
        )
        await conn.execute(
            text("DELETE FROM releases WHERE app_id = :app_id AND name = :name AND id != :keep_id"),
            params,
        )

    await conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_releases_app_name ON releases (app_id, name)"))


async def _migrate_team_ownership(conn: AsyncConnection) -> None:
    """One-time backfill for the multi-team feature: every existing app
    (one-off tasks) and release train that predates `team_id` gets
    auto-assigned to a `Team` matching its current `app_name` - one team per
    distinct app name, created on demand. This runs before any users/admin
    memberships are touched (that part happens later, in
    `seed.ensure_admin_team_memberships`, once an admin user is guaranteed
    to exist) - it only concerns itself with the calendar data's own
    ownership so nothing shows up as "unowned" (site-admin-edit-only) after
    upgrading an existing installation."""
    if not settings.database_url.startswith("sqlite"):
        return

    apps_table_sql = await conn.scalar(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='apps'"))
    trains_table_sql = await conn.scalar(
        text("SELECT sql FROM sqlite_master WHERE type='table' AND name='recurring_tasks'")
    )
    teams_table_sql = await conn.scalar(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='teams'"))
    if not teams_table_sql:
        return

    existing_keys = {row[0] for row in (await conn.execute(text("SELECT key FROM teams"))).fetchall()}

    async def _get_or_create_team(name: str) -> int:
        base_key = _slugify_team_key(name)
        key = base_key
        suffix = 2
        while key in existing_keys:
            existing_id = await conn.scalar(text("SELECT id FROM teams WHERE key = :key"), {"key": key})
            existing_name = await conn.scalar(text("SELECT name FROM teams WHERE key = :key"), {"key": key})
            if existing_name == name:
                return existing_id
            key = f"{base_key}-{suffix}"
            suffix += 1
        result = await conn.execute(
            text(
                "INSERT INTO teams (key, name, description, color, created_at) VALUES (:key, :name, '', '', CURRENT_TIMESTAMP)"
            ),
            {"key": key, "name": name},
        )
        existing_keys.add(key)
        return result.lastrowid

    if apps_table_sql:
        rows = (await conn.execute(text("SELECT id, name FROM apps WHERE team_id IS NULL"))).fetchall()
        for app_id, name in rows:
            team_id = await _get_or_create_team(name)
            await conn.execute(
                text("UPDATE apps SET team_id = :team_id WHERE id = :id"), {"team_id": team_id, "id": app_id}
            )

    if trains_table_sql:
        rows = (await conn.execute(text("SELECT id, app_name FROM recurring_tasks WHERE team_id IS NULL"))).fetchall()
        for train_id, app_name in rows:
            team_id = await _get_or_create_team(app_name)
            await conn.execute(
                text("UPDATE recurring_tasks SET team_id = :team_id WHERE id = :id"),
                {"team_id": team_id, "id": train_id},
            )


async def _migrate_notes_todo_ownership(conn: AsyncConnection) -> None:
    """Backfill `user_id` on pre-existing Notes/To-Do rows (from before
    those became private per-person workspaces) to whichever user has the
    lowest id with role='admin' - typically the original single account
    everyone shared before this feature existed. No-op if there's no admin
    user yet (fresh install) or nothing needs backfilling."""
    if not settings.database_url.startswith("sqlite"):
        return

    users_table_sql = await conn.scalar(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'"))
    if not users_table_sql:
        return
    admin_id = await conn.scalar(text("SELECT id FROM users WHERE role = 'admin' ORDER BY id LIMIT 1"))
    if admin_id is None:
        return

    notes_table_sql = await conn.scalar(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='notes'"))
    if notes_table_sql:
        await conn.execute(text("UPDATE notes SET user_id = :admin_id WHERE user_id IS NULL"), {"admin_id": admin_id})

    folders_table_sql = await conn.scalar(
        text("SELECT sql FROM sqlite_master WHERE type='table' AND name='todo_folders'")
    )
    if folders_table_sql:
        await conn.execute(
            text("UPDATE todo_folders SET user_id = :admin_id WHERE user_id IS NULL"), {"admin_id": admin_id}
        )


async def init_db() -> None:
    """Create all tables if they don't exist yet, then patch any existing
    tables with newly-added columns (see `_add_missing_columns`).

    This is a deliberate simplification vs. a full Alembic migration chain -
    appropriate for a young project. Once the schema stabilizes in real
    production use, swap this for `alembic upgrade head` on startup and keep
    versioned migration scripts under alembic/versions/.
    """
    async with engine.begin() as conn:
        # Import the model package for its side effect of registering every
        # mapper on `Base.metadata`. Without this, `create_all` only sees the
        # models that some already-imported router happened to pull in, so a
        # new (or newly-unreferenced) model's table is silently never created.
        import app.models  # noqa: F401, PLC0415

        await conn.run_sync(Base.metadata.create_all)
        await _add_missing_columns(conn)
        await _migrate_todo_folder_tree_schema(conn)
        await _drop_removed_link_tables(conn)
        await _migrate_environment_tags_table(conn)
        await _migrate_task_positions(conn)
        await _migrate_script_schedules_table(conn)
        await _migrate_apps_unique_constraint(conn)
        await _migrate_releases_unique_constraint(conn)
        await _migrate_team_ownership(conn)
        await _migrate_notes_todo_ownership(conn)
        await _migrate_missing_indexes(conn)
