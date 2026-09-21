"""Admin-facing usage report and cleanup operations for the repo runner.

All query logic lives here so the router stays thin and tests can exercise
the data layer without going through HTTP. Every aggregate query avoids
selecting ``ExecutionLog.output`` — that TEXT column can be megabytes per
row; pulling it into Python just to count or sum would be catastrophic on a
production-sized table.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import LargeBinary, case, cast, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.git import GitRepo, RepoScript, RepoScriptSchedule, UserSecret
from app.models.script import ExecutionLog
from app.models.user import User
from app.services.repo_runner import directory_size_bytes, sandbox_root

# A runner run that has actually completed.
#
# Runner rows are written when the run *starts* so the UI can show it live and
# give it a job number, which means this table always contains rows whose
# columns still hold their pre-run defaults (``success=False``,
# ``returncode=-1``, ``duration_s=0``). Those defaults are indistinguishable
# from a genuine failure, so every aggregate and every delete in this module
# must go through this predicate: reporting would inflate the failure count,
# and deleting would orphan a live run whose finalizer then updates nothing.
_FINISHED_RUNNER_RUN = ExecutionLog.repo_script_id.isnot(None) & ExecutionLog.finished_at.isnot(None)


# ---------------------------------------------------------------------------
# Overview report
# ---------------------------------------------------------------------------


def _output_bytes():
    """Stored size of a run's captured output, in real bytes.

    SQLite's `length()` counts *characters* on a TEXT value, so a log
    containing any non-ASCII - a box-drawing progress bar, an accented
    name, an emoji in a commit message - would be under-reported, and this
    number exists precisely so an admin can trust it when deciding what to
    delete. Casting to BLOB first makes `length()` count bytes.
    """
    return func.length(cast(ExecutionLog.output, LargeBinary))


async def overview(db: AsyncSession) -> dict:
    """Build the full admin overview in a small number of aggregate queries,
    never loading individual rows or the ``output`` column."""

    now = datetime.now(timezone.utc)
    cutoff_24h = now - timedelta(hours=24)
    cutoff_7d = now - timedelta(days=7)
    cutoff_30d = now - timedelta(days=30)

    # --- entity counts (repos, scripts, schedules, secrets) ---------------
    counts = {}
    for label, stmt in (
        ("repos", select(func.count()).select_from(GitRepo)),
        ("scripts", select(func.count()).select_from(RepoScript)),
        (
            "enabled_schedules",
            select(func.count()).select_from(RepoScriptSchedule).where(RepoScriptSchedule.enabled.is_(True)),
        ),
        ("secrets", select(func.count()).select_from(UserSecret)),
    ):
        counts[label] = (await db.execute(stmt)).scalar_one()

    # --- runner run aggregates (single query) -----------------------------
    # Runner rows are inserted when the run STARTS, so an in-flight run is
    # sitting in this table with the column defaults: success=False,
    # returncode=-1, duration_s=0. Counting those would report work that is
    # currently going fine as failures, and drag the average duration toward
    # zero. Every aggregate below therefore looks only at finished rows.
    is_runner = _FINISHED_RUNNER_RUN

    runner_agg_stmt = select(
        func.count().label("total"),
        func.sum(case((ExecutionLog.started_at >= cutoff_24h, 1), else_=0)).label("runs_24h"),
        func.sum(case((ExecutionLog.started_at >= cutoff_7d, 1), else_=0)).label("runs_7d"),
        func.sum(case((ExecutionLog.started_at >= cutoff_30d, 1), else_=0)).label("runs_30d"),
        func.sum(case((ExecutionLog.success.is_(True), 1), else_=0)).label("success_count"),
        func.sum(case((ExecutionLog.success.is_(False), 1), else_=0)).label("failure_count"),
        func.coalesce(func.sum(ExecutionLog.duration_s), 0).label("total_duration_s"),
        func.coalesce(func.avg(ExecutionLog.duration_s), 0).label("avg_duration_s"),
    ).where(is_runner)
    row = (await db.execute(runner_agg_stmt)).one()
    totals = {
        "total_runs": row.total or 0,
        "runs_24h": row.runs_24h or 0,
        "runs_7d": row.runs_7d or 0,
        "runs_30d": row.runs_30d or 0,
        "success_count": row.success_count or 0,
        "failure_count": row.failure_count or 0,
        "total_duration_s": float(row.total_duration_s),
        "avg_duration_s": round(float(row.avg_duration_s), 2),
    }

    # --- per-user breakdown (single query, grouped) -----------------------
    per_user_stmt = (
        select(
            ExecutionLog.run_owner_id,
            func.coalesce(User.username, None).label("username"),
            func.count().label("total"),
            func.sum(case((ExecutionLog.started_at >= cutoff_24h, 1), else_=0)).label("runs_24h"),
            func.sum(case((ExecutionLog.started_at >= cutoff_7d, 1), else_=0)).label("runs_7d"),
            func.sum(case((ExecutionLog.started_at >= cutoff_30d, 1), else_=0)).label("runs_30d"),
            func.sum(case((ExecutionLog.success.is_(False), 1), else_=0)).label("failure_count"),
            func.coalesce(func.sum(ExecutionLog.duration_s), 0).label("total_duration_s"),
            func.coalesce(func.sum(_output_bytes()), 0).label("output_bytes"),
            func.max(ExecutionLog.started_at).label("last_run_at"),
        )
        .outerjoin(User, ExecutionLog.run_owner_id == User.id)
        .where(is_runner)
        .group_by(ExecutionLog.run_owner_id, User.username)
        .order_by(func.sum(case((ExecutionLog.started_at >= cutoff_30d, 1), else_=0)).desc())
    )
    per_user_rows = (await db.execute(per_user_stmt)).all()
    per_user = []
    for r in per_user_rows:
        label = r.username if r.username else "(no owner — predates run_owner_id)"
        per_user.append(
            {
                "user_id": r.run_owner_id,
                "username": label,
                "total_runs": r.total or 0,
                "runs_24h": r.runs_24h or 0,
                "runs_7d": r.runs_7d or 0,
                "runs_30d": r.runs_30d or 0,
                "failure_count": r.failure_count or 0,
                "total_duration_s": float(r.total_duration_s),
                "output_bytes": r.output_bytes or 0,
                "last_run_at": r.last_run_at.isoformat() if r.last_run_at else None,
            }
        )

    # --- storage: output bytes split by source ----------------------------
    storage_stmt = select(
        func.coalesce(func.sum(case((ExecutionLog.repo_script_id.isnot(None), _output_bytes()), else_=0)), 0).label(
            "runner_output_bytes"
        ),
        func.coalesce(func.sum(case((ExecutionLog.repo_script_id.is_(None), _output_bytes()), else_=0)), 0).label(
            "builtin_output_bytes"
        ),
    )
    srow = (await db.execute(storage_stmt)).one()

    # On-disk sandbox size — blocking I/O, run in a thread.
    root = sandbox_root()
    sandbox_bytes, sandbox_count = await asyncio.to_thread(_sandbox_disk_usage, root)

    storage = {
        "runner_output_bytes": srow.runner_output_bytes or 0,
        "builtin_output_bytes": srow.builtin_output_bytes or 0,
        "sandbox_bytes": sandbox_bytes,
        "sandbox_count": sandbox_count,
        "repo_run_log_retention_days": settings.repo_run_log_retention_days,
    }

    # --- top scripts by 30d run count -------------------------------------
    top_scripts_stmt = (
        select(
            ExecutionLog.repo_script_id,
            func.count().label("run_count"),
            func.coalesce(RepoScript.name, None).label("script_name"),
            func.coalesce(GitRepo.name, None).label("repo_name"),
        )
        .outerjoin(RepoScript, ExecutionLog.repo_script_id == RepoScript.id)
        .outerjoin(GitRepo, RepoScript.repo_id == GitRepo.id)
        .where(is_runner, ExecutionLog.started_at >= cutoff_30d)
        .group_by(ExecutionLog.repo_script_id, RepoScript.name, GitRepo.name)
        .order_by(func.count().desc())
        .limit(20)
    )
    top_rows = (await db.execute(top_scripts_stmt)).all()
    top_scripts = []
    for tr in top_rows:
        name = tr.script_name if tr.script_name else f"(deleted script #{tr.repo_script_id})"
        repo = tr.repo_name if tr.repo_name else "(deleted repo)"
        top_scripts.append(
            {
                "repo_script_id": tr.repo_script_id,
                "script_name": name,
                "repo_name": repo,
                "run_count_30d": tr.run_count or 0,
            }
        )

    return {
        "counts": counts,
        "totals": totals,
        "per_user": per_user,
        "storage": storage,
        "top_scripts_30d": top_scripts,
    }


def _sandbox_disk_usage(root) -> tuple[int, int]:
    """Total bytes and number of immediate child directories under the
    sandbox root. Returns (0, 0) if the directory doesn't exist yet."""
    if not root.is_dir():
        return 0, 0
    children = [c for c in root.iterdir() if c.is_dir()]
    total = sum(directory_size_bytes(c) for c in children)
    return total, len(children)


# ---------------------------------------------------------------------------
# Deletion helpers — always return (rows_deleted, bytes_freed_estimate)
# ---------------------------------------------------------------------------


async def delete_runner_logs_older_than(db: AsyncSession, days: int) -> tuple[int, int]:
    """Delete runner-only execution logs older than *days* days. Returns
    ``(rows_deleted, bytes_freed)`` where bytes is the sum of
    ``LENGTH(output)`` on the deleted rows — measured *before* the delete
    so the caller can report it."""

    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    # `finished_at IS NULL` means the run is still executing. Deleting its row
    # would orphan the live run: the finalizer updates zero rows and the
    # result is lost silently. Never delete a run that is in flight, however
    # old its start time looks.
    is_runner = _FINISHED_RUNNER_RUN

    # Measure first, delete second — we can't sum output length after the
    # rows are gone.
    condition = is_runner & (ExecutionLog.started_at < cutoff) if days > 0 else is_runner
    size_stmt = select(
        func.count().label("cnt"),
        func.coalesce(func.sum(_output_bytes()), 0).label("bytes"),
    ).where(condition)
    mrow = (await db.execute(size_stmt)).one()
    count = mrow.cnt or 0
    freed = mrow.bytes or 0

    if count:
        del_stmt = delete(ExecutionLog).where(condition)
        await db.execute(del_stmt)
        await db.commit()

    return count, freed


async def delete_runner_logs_for_user(db: AsyncSession, user_id: int) -> tuple[int, int]:
    """Delete all runner logs owned by one user. Returns
    ``(rows_deleted, bytes_freed)``."""
    is_runner = _FINISHED_RUNNER_RUN  # never delete an in-flight run
    owner_match = ExecutionLog.run_owner_id == user_id
    condition = is_runner & owner_match

    size_stmt = select(
        func.count().label("cnt"),
        func.coalesce(func.sum(_output_bytes()), 0).label("bytes"),
    ).where(condition)
    mrow = (await db.execute(size_stmt)).one()
    count = mrow.cnt or 0
    freed = mrow.bytes or 0

    if count:
        del_stmt = delete(ExecutionLog).where(condition)
        await db.execute(del_stmt)
        await db.commit()

    return count, freed
