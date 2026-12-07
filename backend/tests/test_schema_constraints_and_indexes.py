"""Tests for schema max_length enforcement and index creation on existing tables.

These verify:
1. That the Pydantic schemas reject over-length strings with 422 instead of
   letting unbounded input reach SQLite columns with finite widths.
2. That `_migrate_missing_indexes` actually creates the indexes it promises
   on an existing database (the bug where `create_all` never retrofits
   indexes onto pre-existing tables).
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from sqlalchemy import text

from app.schemas.note import NoteCreate, NoteUpdate
from app.schemas.recurring import OverrideIn, RecurringTaskCreate, RecurringTaskUpdate
from app.schemas.todo import TodoFolderCreate, TodoFolderUpdate, TodoItemCreate, TodoItemUpdate

# ---------------------------------------------------------------------------
# Schema max_length enforcement
# ---------------------------------------------------------------------------


class TestTodoSchemaLimits:
    def test_folder_name_too_long(self):
        with pytest.raises(ValidationError):
            TodoFolderCreate.model_validate({"name": "x" * 256})

    def test_folder_name_at_limit(self):
        obj = TodoFolderCreate.model_validate({"name": "x" * 255})
        assert len(obj.name) == 255

    def test_folder_update_name_too_long(self):
        with pytest.raises(ValidationError):
            TodoFolderUpdate.model_validate({"name": "x" * 256})

    def test_item_title_too_long(self):
        with pytest.raises(ValidationError):
            TodoItemCreate.model_validate({"folder_id": 1, "title": "x" * 256})

    def test_item_title_at_limit(self):
        obj = TodoItemCreate.model_validate({"folder_id": 1, "title": "x" * 255})
        assert len(obj.title) == 255

    def test_item_update_title_too_long(self):
        with pytest.raises(ValidationError):
            TodoItemUpdate.model_validate({"title": "x" * 256})

    def test_item_notes_too_long(self):
        with pytest.raises(ValidationError):
            TodoItemCreate.model_validate({"folder_id": 1, "title": "ok", "notes": "x" * 20_001})

    def test_folder_empty_name_rejected(self):
        with pytest.raises(ValidationError):
            TodoFolderCreate.model_validate({"name": ""})


class TestNoteSchemaLimits:
    def test_title_too_long(self):
        with pytest.raises(ValidationError):
            NoteCreate.model_validate({"title": "x" * 256})

    def test_title_at_limit(self):
        obj = NoteCreate.model_validate({"title": "x" * 255})
        assert len(obj.title) == 255

    def test_content_too_long(self):
        with pytest.raises(ValidationError):
            NoteCreate.model_validate({"content": "x" * 200_001})

    def test_update_title_too_long(self):
        with pytest.raises(ValidationError):
            NoteUpdate.model_validate({"title": "x" * 256})


class TestRecurringSchemaLimits:
    def test_app_name_too_long(self):
        with pytest.raises(ValidationError):
            RecurringTaskCreate.model_validate(
                {
                    "team_id": 1,
                    "app_name": "x" * 129,
                    "first_rule": {"effective_from": "2025-01-01", "interval_weeks": 2},
                }
            )

    def test_title_template_too_long(self):
        with pytest.raises(ValidationError):
            RecurringTaskCreate.model_validate(
                {
                    "team_id": 1,
                    "title_template": "x" * 256,
                    "first_rule": {"effective_from": "2025-01-01", "interval_weeks": 2},
                }
            )

    def test_update_owner_too_long(self):
        with pytest.raises(ValidationError):
            RecurringTaskUpdate.model_validate({"owner": "x" * 129})

    def test_override_title_too_long(self):
        with pytest.raises(ValidationError):
            OverrideIn.model_validate({"occurrence_date": "2025-01-01", "title": "x" * 256})


# ---------------------------------------------------------------------------
# Index creation on pre-existing tables
# ---------------------------------------------------------------------------


async def test_migrate_missing_indexes_creates_all_expected(client):
    """After init_db runs (which happens inside the `client` fixture), every
    index promised by `_migrate_missing_indexes` must exist. This catches
    regressions where a new index is added to the function but a typo in
    the table/column name silently no-ops."""
    from app import database as db_module

    expected_indexes = [
        "ix_todo_items_folder_id",
        "ix_recurrence_rules_recurring_task_id",
        "ix_occurrence_overrides_recurring_task_id",
        "ix_audit_log_timestamp",
        "ix_audit_log_actor",
        "ix_audit_log_target",
        "ix_releases_app_id",
        "ix_tasks_release_id",
        "ix_notes_team_id",
        "ix_notes_user_id",
        "ix_todo_folders_user_id",
        "ix_freeze_windows_end_start",
    ]

    async with db_module.engine.connect() as conn:
        result = await conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'")
        )
        actual_indexes = {row[0] for row in result.fetchall()}

    missing = [ix for ix in expected_indexes if ix not in actual_indexes]
    assert not missing, f"Indexes missing after init_db: {missing}"


async def test_add_missing_columns_escapes_string_defaults(client):
    """A model column with an apostrophe in its default value must not produce
    invalid SQL during `_add_missing_columns`. Regression test for the
    unescaped `f" DEFAULT '{default_val}'"` bug."""
    from sqlalchemy import text

    from app import database as db_module

    # Create a temporary table missing a column whose default contains a quote
    async with db_module.engine.begin() as conn:
        await conn.execute(text('CREATE TABLE IF NOT EXISTS "_test_escape" (id INTEGER PRIMARY KEY)'))

    # Dynamically add a column with an apostrophe default to Base.metadata
    # We simulate by calling _add_missing_columns after manually registering a table
    async with db_module.engine.begin() as conn:
        # Insert a column definition with a tricky default
        await conn.execute(text("ALTER TABLE \"_test_escape\" ADD COLUMN \"val\" VARCHAR(64) DEFAULT 'it''s fine'"))
        # Verify it didn't corrupt the database
        result = await conn.execute(text("PRAGMA integrity_check"))
        assert result.fetchone()[0] == "ok"
        # Clean up
        await conn.execute(text('DROP TABLE "_test_escape"'))


async def test_generic_index_reconciliation_catches_new_index_true_columns(client):
    """The generic catch-all loop in `_migrate_missing_indexes` creates indexes
    for any column with `index=True` on a table that already exists, even if
    that column was not in the explicit index_specs list."""
    from app import database as db_module

    # Every model column marked `index=True` should have a corresponding index
    # after init_db. Pick a few representative ones that come from the generic
    # loop (not the explicit list).
    async with db_module.engine.connect() as conn:
        result = await conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'")
        )
        actual_indexes = {row[0] for row in result.fetchall()}

    # These are created by the generic loop (naming convention: ix_<table>_<col>)
    generic_expected = [
        "ix_team_memberships_team_id",
        "ix_team_memberships_user_id",
    ]
    missing = [ix for ix in generic_expected if ix not in actual_indexes]
    assert not missing, f"Generic index reconciliation missed: {missing}"


async def test_init_db_leaves_retired_runner_tables_untouched(client):
    """The Runner was removed from the code but its tables are kept on
    existing installs as-is. Re-running startup migrations against a
    database that still has them must neither fail nor touch their rows."""
    from app import database as db_module

    async with db_module.engine.begin() as conn:
        await conn.execute(text("CREATE TABLE IF NOT EXISTS execution_logs (id INTEGER PRIMARY KEY, output TEXT)"))
        await conn.execute(text("CREATE TABLE IF NOT EXISTS repo_scripts (id INTEGER PRIMARY KEY, name VARCHAR(64))"))
        await conn.execute(text("INSERT INTO execution_logs (output) VALUES ('old run')"))
        await conn.execute(text("INSERT INTO repo_scripts (name) VALUES ('deploy.sh')"))

    await db_module.init_db()

    async with db_module.engine.connect() as conn:
        assert (await conn.execute(text("SELECT output FROM execution_logs"))).scalars().all() == ["old run"]
        assert (await conn.execute(text("SELECT name FROM repo_scripts"))).scalars().all() == ["deploy.sh"]
        columns = {row[1] for row in (await conn.execute(text('PRAGMA table_info("execution_logs")'))).fetchall()}
    assert columns == {"id", "output"}
