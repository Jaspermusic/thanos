"""Tests for the audit_log and execution_logs retention jobs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app import database as db_module
from app.models.audit import AuditLog
from app.models.script import ExecutionLog
from app.services.scheduler import (
    purge_old_audit_logs,
    purge_old_execution_logs,
)

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# Rows are inserted through the ORM models rather than raw SQL on purpose:
# that is how production writes them, so the stored timestamp format here is
# byte-for-byte what the retention job will actually be comparing against. A
# raw INSERT binding a tz-aware datetime stores a '+00:00' suffix that no
# real row has, which would make these tests pass against a format that
# never occurs.


async def _insert_audit_rows(timestamps: list[datetime]) -> None:
    async with db_module.SessionLocal() as db:
        db.add_all(
            [
                AuditLog(timestamp=ts, actor="bot", action="test.action", target="", detail={}, ip="")
                for ts in timestamps
            ]
        )
        await db.commit()


async def _count_audit_rows() -> int:
    async with db_module.SessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(AuditLog))).scalar_one()


async def _insert_execution_rows(timestamps: list[datetime]) -> None:
    async with db_module.SessionLocal() as db:
        db.add_all(
            [
                ExecutionLog(
                    script_name="test.sh",
                    task_ref="adhoc",
                    triggered_by="test",
                    params={},
                    success=True,
                    returncode=0,
                    output="",
                    duration_s=0.0,
                    started_at=ts,
                    finished_at=ts,
                )
                for ts in timestamps
            ]
        )
        await db.commit()


async def _count_execution_rows() -> int:
    async with db_module.SessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(ExecutionLog))).scalar_one()


# ---------------------------------------------------------------------------
# audit_log retention
# ---------------------------------------------------------------------------


async def test_audit_retention_deletes_old_rows(client, admin_token, monkeypatch, runtime_settings):
    """Rows older than the configured cutoff are pruned; recent rows survive."""
    runtime_settings(audit_retention_days=30)
    now = datetime.now(timezone.utc)
    old = [now - timedelta(days=60 + i) for i in range(3)]
    recent = [now - timedelta(days=5), now]
    await _insert_audit_rows(old + recent)

    before = await _count_audit_rows()
    assert before >= 5  # at least our 5 inserted rows (plus any from login)

    await purge_old_audit_logs()

    after = await _count_audit_rows()
    # The 3 old rows should be gone; the 2 recent ones (and any login-
    # generated ones) must survive.
    assert after == before - 3


async def test_audit_retention_noop_when_nothing_old(client, admin_token, monkeypatch, runtime_settings):
    """A run with nothing past the cutoff deletes zero rows."""
    runtime_settings(audit_retention_days=365)
    now = datetime.now(timezone.utc)
    await _insert_audit_rows([now, now - timedelta(days=10)])
    before = await _count_audit_rows()

    await purge_old_audit_logs()

    assert await _count_audit_rows() == before


async def test_audit_retention_batching(client, admin_token, monkeypatch, runtime_settings):
    """Batching loop processes more rows than a single batch limit."""
    runtime_settings(audit_retention_days=1)
    monkeypatch.setattr("app.services.scheduler._RETENTION_BATCH_SIZE", 3)
    now = datetime.now(timezone.utc)
    old = [now - timedelta(days=10)] * 7
    recent = [now]
    await _insert_audit_rows(old + recent)
    before = await _count_audit_rows()

    await purge_old_audit_logs()

    after = await _count_audit_rows()
    assert after == before - 7


# ---------------------------------------------------------------------------
# execution_logs retention
# ---------------------------------------------------------------------------


async def test_execution_log_retention_deletes_old_rows(client, admin_token, monkeypatch, runtime_settings):
    runtime_settings(execution_log_retention_days=30)
    now = datetime.now(timezone.utc)
    old = [now - timedelta(days=60 + i) for i in range(4)]
    recent = [now - timedelta(days=5), now]
    await _insert_execution_rows(old + recent)

    before = await _count_execution_rows()
    assert before >= 6

    await purge_old_execution_logs()

    assert await _count_execution_rows() == before - 4


async def test_execution_log_retention_noop_when_nothing_old(client, admin_token, monkeypatch, runtime_settings):
    runtime_settings(execution_log_retention_days=365)
    now = datetime.now(timezone.utc)
    await _insert_execution_rows([now, now - timedelta(days=10)])
    before = await _count_execution_rows()

    await purge_old_execution_logs()

    assert await _count_execution_rows() == before


async def test_execution_log_retention_batching(client, admin_token, monkeypatch, runtime_settings):
    runtime_settings(execution_log_retention_days=1)
    monkeypatch.setattr("app.services.scheduler._RETENTION_BATCH_SIZE", 3)
    now = datetime.now(timezone.utc)
    old = [now - timedelta(days=10)] * 8
    recent = [now]
    await _insert_execution_rows(old + recent)
    before = await _count_execution_rows()

    await purge_old_execution_logs()

    assert await _count_execution_rows() == before - 8


# ---------------------------------------------------------------------------
# Retention predicate disjointness: built-in vs runner logs
# ---------------------------------------------------------------------------


async def _insert_repo_run_rows(timestamps: list[datetime]) -> None:
    """Insert ExecutionLog rows with repo_script_id set (runner logs)."""
    async with db_module.SessionLocal() as db:
        db.add_all(
            [
                ExecutionLog(
                    script_name="repo:deploy.sh",
                    task_ref="repo_schedule:1",
                    triggered_by="cron:1",
                    params={},
                    success=True,
                    returncode=0,
                    output="",
                    duration_s=0.0,
                    started_at=ts,
                    finished_at=ts,
                    repo_script_id=42,
                )
                for ts in timestamps
            ]
        )
        await db.commit()


async def test_repo_run_retention_deletes_runner_logs(client, admin_token, monkeypatch, runtime_settings):
    """The new repo-run retention job deletes runner logs (repo_script_id
    set) past the 7-day default, and leaves built-in logs alone."""
    from app.services.scheduler import purge_old_repo_run_logs

    runtime_settings(repo_run_log_retention_days=7)
    now = datetime.now(timezone.utc)

    # 10-day-old runner log — should be deleted.
    await _insert_repo_run_rows([now - timedelta(days=10)])
    # 10-day-old built-in log — should survive.
    await _insert_execution_rows([now - timedelta(days=10)])
    before = await _count_execution_rows()
    assert before >= 2

    await purge_old_repo_run_logs()

    after = await _count_execution_rows()
    assert after == before - 1


async def test_builtin_retention_ignores_runner_logs(client, admin_token, monkeypatch, runtime_settings):
    """The built-in retention job (90-day default) does NOT delete runner
    logs, even ones older than 90 days."""
    runtime_settings(execution_log_retention_days=90)
    now = datetime.now(timezone.utc)

    # 100-day-old runner log — must NOT be touched by the built-in job.
    await _insert_repo_run_rows([now - timedelta(days=100)])
    # 100-day-old built-in log — should be deleted.
    await _insert_execution_rows([now - timedelta(days=100)])
    before = await _count_execution_rows()
    assert before >= 2

    await purge_old_execution_logs()

    after = await _count_execution_rows()
    # Only the built-in log was deleted; the runner log survives.
    assert after == before - 1


async def test_disjoint_predicates_at_boundary(client, admin_token, monkeypatch, runtime_settings):
    """Both jobs running in sequence delete exactly what they should and
    nothing else: runner logs on a 7-day window, built-in logs on 90 days."""
    from app.services.scheduler import purge_old_repo_run_logs

    runtime_settings(execution_log_retention_days=90)
    runtime_settings(repo_run_log_retention_days=7)
    now = datetime.now(timezone.utc)

    # Runner log: 10 days old — deleted by repo job, ignored by built-in.
    await _insert_repo_run_rows([now - timedelta(days=10)])
    # Built-in log: 10 days old — ignored by both (under 90-day cutoff).
    await _insert_execution_rows([now - timedelta(days=10)])
    # Built-in log: 100 days old — deleted by built-in job only.
    await _insert_execution_rows([now - timedelta(days=100)])
    before = await _count_execution_rows()

    await purge_old_repo_run_logs()
    await purge_old_execution_logs()

    after = await _count_execution_rows()
    # 2 deleted (1 runner + 1 old built-in), 1 survives (10-day built-in).
    assert after == before - 2


# ---------------------------------------------------------------------------
# Orphan run-artifact directories
# ---------------------------------------------------------------------------


async def test_orphan_artifact_dirs_are_purged(tmp_path, monkeypatch):
    """Artifact directories live outside the sandbox root so they survive the
    run that produced them. Nothing else deletes them, so once the history
    row is purged the directory is unreachable *and* permanent - which is
    unbounded disk growth. `purge_orphan_run_artifacts` is the only thing
    that reclaims it."""
    import os

    from app.services import scheduler as scheduler_mod

    root = tmp_path / "run_artifacts"
    root.mkdir()
    monkeypatch.setattr("app.services.repo_runner.artifacts_root", lambda: root)

    # A run that still has its history row, and one whose row is gone.
    async with db_module.SessionLocal() as db:
        row = ExecutionLog(
            script_name="repo:deploy.sh",
            task_ref="adhoc",
            triggered_by="test",
            params={},
            success=True,
            returncode=0,
            output="",
            duration_s=0.0,
            started_at=datetime.now(timezone.utc),
            finished_at=datetime.now(timezone.utc),
            repo_script_id=42,
        )
        db.add(row)
        await db.commit()
        live_job = row.id

    stale = datetime.now(timezone.utc) - scheduler_mod._ARTIFACT_ORPHAN_GRACE - timedelta(minutes=5)
    stale_ts = stale.timestamp()

    live_dir = root / str(live_job)
    orphan_dir = root / str(live_job + 10_000)
    recent_orphan = root / str(live_job + 20_000)
    junk_dir = root / "not-a-job"
    for d in (live_dir, orphan_dir, recent_orphan, junk_dir):
        d.mkdir()
        (d / "out.txt").write_text("x")
    # Age the directories the job is meant to reclaim.
    for d in (live_dir, orphan_dir, junk_dir):
        os.utime(d, (stale_ts, stale_ts))

    removed = await scheduler_mod.purge_orphan_run_artifacts()

    assert removed == 1
    assert live_dir.exists(), "a directory whose history row still exists must be kept"
    assert not orphan_dir.exists(), "the orphaned directory must be reclaimed"
    assert recent_orphan.exists(), "the grace period must protect a just-created directory"
    assert junk_dir.exists(), "a non-job directory must never be touched"
