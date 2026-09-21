"""Tests for repo-script schedule wiring in the APScheduler system."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app import database as db_module
from app.models.git import GitRepo, RepoScript, RepoScriptSchedule
from app.services.scheduler import (
    _run_repo_schedule,
    remove_repo_schedule_job,
    repo_schedule_job_id,
    scheduler,
    sync_repo_schedule_job,
)

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Helpers — create the minimal ORM rows a schedule needs.
# ---------------------------------------------------------------------------


async def _create_user_id(client, admin_token: str) -> int:
    """Return the admin user's id (the only user created by the seed)."""
    resp = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {admin_token}"})
    return resp.json()["id"]


async def _create_repo(db, user_id: int) -> GitRepo:
    repo = GitRepo(
        name="test-repo",
        url="https://github.com/acme/tools.git",
        default_ref="main",
        user_id=user_id,
    )
    db.add(repo)
    await db.flush()
    return repo


async def _create_script(db, repo: GitRepo, *, enabled: bool = True) -> RepoScript:
    script = RepoScript(
        repo_id=repo.id,
        name="deploy.sh",
        entry_path="deploy.sh",
        user_id=repo.user_id,
        is_enabled=enabled,
    )
    db.add(script)
    await db.flush()
    return script


async def _create_schedule(
    db,
    script: RepoScript,
    *,
    enabled: bool = True,
    args: str = "",
    user_id: int | None = None,
) -> RepoScriptSchedule:
    sched = RepoScriptSchedule(
        repo_script_id=script.id,
        cron_expression="0 3 * * *",
        timezone="IST",
        args=args,
        enabled=enabled,
        user_id=user_id,
    )
    db.add(sched)
    await db.commit()
    return sched


# ---------------------------------------------------------------------------
# sync_repo_schedule_job
# ---------------------------------------------------------------------------


async def test_sync_registers_job(client, admin_token):
    """An enabled schedule produces a matching APScheduler job."""
    user_id = await _create_user_id(client, admin_token)
    async with db_module.SessionLocal() as db:
        repo = await _create_repo(db, user_id)
        script = await _create_script(db, repo)
        sched = await _create_schedule(db, script, user_id=user_id)
        schedule_id = sched.id

    # The scheduler must be running for add_job to work.
    if not scheduler.running:
        scheduler.start(paused=True)
    try:
        await sync_repo_schedule_job(schedule_id)
        job = scheduler.get_job(repo_schedule_job_id(schedule_id))
        assert job is not None
    finally:
        remove_repo_schedule_job(schedule_id)


async def test_sync_removes_job_when_disabled(client, admin_token):
    user_id = await _create_user_id(client, admin_token)
    async with db_module.SessionLocal() as db:
        repo = await _create_repo(db, user_id)
        script = await _create_script(db, repo)
        sched = await _create_schedule(db, script, enabled=False, user_id=user_id)
        schedule_id = sched.id

    if not scheduler.running:
        scheduler.start(paused=True)
    try:
        await sync_repo_schedule_job(schedule_id)
        assert scheduler.get_job(repo_schedule_job_id(schedule_id)) is None
    finally:
        remove_repo_schedule_job(schedule_id)


async def test_sync_removes_job_when_deleted(client, admin_token):
    """If the schedule row no longer exists, the APScheduler job is removed."""
    if not scheduler.running:
        scheduler.start(paused=True)
    try:
        # A non-existent id should just cleanly remove (noop).
        await sync_repo_schedule_job(999999)
        assert scheduler.get_job(repo_schedule_job_id(999999)) is None
    finally:
        remove_repo_schedule_job(999999)


# ---------------------------------------------------------------------------
# _run_repo_schedule
# ---------------------------------------------------------------------------


async def test_run_calls_execute_with_run_as_user_id(client, admin_token, monkeypatch):
    """The security boundary: `run_as_user_id` must equal `schedule.user_id`."""
    user_id = await _create_user_id(client, admin_token)
    async with db_module.SessionLocal() as db:
        repo = await _create_repo(db, user_id)
        script = await _create_script(db, repo)
        sched = await _create_schedule(db, script, user_id=user_id)
        schedule_id = sched.id

    mock_execute = AsyncMock(return_value=("run-abc", 1))
    monkeypatch.setattr("app.services.repo_run_service.execute_repo_script", mock_execute)

    await _run_repo_schedule(schedule_id)

    mock_execute.assert_called_once()
    call_kwargs = mock_execute.call_args
    assert call_kwargs.kwargs["run_as_user_id"] == user_id
    assert call_kwargs.kwargs["triggered_by"] == f"cron:{schedule_id}"
    assert call_kwargs.kwargs["task_ref"] == f"repo_schedule:{schedule_id}"


async def test_run_updates_last_triggered_at(client, admin_token, monkeypatch):
    user_id = await _create_user_id(client, admin_token)
    async with db_module.SessionLocal() as db:
        repo = await _create_repo(db, user_id)
        script = await _create_script(db, repo)
        sched = await _create_schedule(db, script, user_id=user_id)
        schedule_id = sched.id
        assert sched.last_triggered_at is None

    monkeypatch.setattr(
        "app.services.repo_run_service.execute_repo_script",
        AsyncMock(return_value=("run-xyz", 7)),
    )

    await _run_repo_schedule(schedule_id)

    async with db_module.SessionLocal() as db:
        result = await db.execute(select(RepoScriptSchedule).where(RepoScriptSchedule.id == schedule_id))
        updated = result.scalar_one()
        assert updated.last_triggered_at is not None


async def test_run_skips_when_script_missing(client, admin_token, monkeypatch):
    """No exception when the script row has been deleted."""
    user_id = await _create_user_id(client, admin_token)
    async with db_module.SessionLocal() as db:
        repo = await _create_repo(db, user_id)
        script = await _create_script(db, repo)
        sched = await _create_schedule(db, script, user_id=user_id)
        schedule_id = sched.id
        # Delete the script to simulate it being removed.
        await db.delete(script)
        await db.commit()

    mock_execute = AsyncMock(return_value=("run-abc", 1))
    monkeypatch.setattr("app.services.repo_run_service.execute_repo_script", mock_execute)

    # Should not raise.
    await _run_repo_schedule(schedule_id)
    mock_execute.assert_not_called()


async def test_run_skips_when_script_disabled(client, admin_token, monkeypatch):
    user_id = await _create_user_id(client, admin_token)
    async with db_module.SessionLocal() as db:
        repo = await _create_repo(db, user_id)
        script = await _create_script(db, repo, enabled=False)
        sched = await _create_schedule(db, script, user_id=user_id)
        schedule_id = sched.id

    mock_execute = AsyncMock(return_value=("run-abc", 1))
    monkeypatch.setattr("app.services.repo_run_service.execute_repo_script", mock_execute)

    await _run_repo_schedule(schedule_id)
    mock_execute.assert_not_called()


async def test_run_skips_when_schedule_missing(client, admin_token, monkeypatch):
    """A schedule id that doesn't exist should not raise."""
    mock_execute = AsyncMock(return_value=("run-abc", 1))
    monkeypatch.setattr("app.services.repo_run_service.execute_repo_script", mock_execute)

    await _run_repo_schedule(999999)
    mock_execute.assert_not_called()


async def test_args_split_with_shlex(client, admin_token, monkeypatch):
    """Quoted arguments with spaces survive as single elements."""
    user_id = await _create_user_id(client, admin_token)
    async with db_module.SessionLocal() as db:
        repo = await _create_repo(db, user_id)
        script = await _create_script(db, repo)
        sched = await _create_schedule(db, script, user_id=user_id, args='--env "hello world" --flag')
        schedule_id = sched.id

    mock_execute = AsyncMock(return_value=("run-shlex", 8))
    monkeypatch.setattr("app.services.repo_run_service.execute_repo_script", mock_execute)

    await _run_repo_schedule(schedule_id)

    call_kwargs = mock_execute.call_args
    extra = call_kwargs.kwargs["extra_args"]
    assert extra == ["--env", "hello world", "--flag"]
