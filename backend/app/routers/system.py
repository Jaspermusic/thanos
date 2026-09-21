"""System status endpoint backing the Dashboard page - a lightweight,
JSON-friendly companion to the Prometheus /metrics endpoint (which is great
for scraping but awkward to render directly in a UI). Everything here is
cheap to compute (row counts, in-process counters, resource usage) so it's
safe to poll every few seconds from the frontend without adding real load.
"""

from __future__ import annotations

import asyncio
import resource
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import features
from app.config import settings
from app.database import get_db
from app.models.freeze import FreezeSyncStatus, FreezeWindow
from app.models.recurring import RecurringTask
from app.models.task import AppEntity, Release, Task
from app.models.team import TeamMembership
from app.models.todo import TodoFolder, TodoItem
from app.security import Role, get_current_user, role_of
from app.services import app_settings
from app.services.db_backup import list_backups

router = APIRouter(prefix="/api/system", tags=["system"])

PROCESS_START = time.time()


@router.get("/config")
async def deployment_config():
    """Mode + feature matrix for the frontend.

    Deliberately unauthenticated: the login screen itself needs to know
    whether this is a local single-account copy before anyone has a token,
    and the sidebar needs it to decide which sections exist. It exposes no
    secrets - only the deployment mode and the names of enabled features,
    both of which are already obvious from the UI a second later.

    This is the single source of truth shared with the backend (see
    app/features.py). The frontend must not keep its own copy of the
    matrix, or the two will drift and a feature will end up hidden in the
    UI while its endpoints stay reachable (or worse, the reverse).

    The `ui` block carries the runtime-tunable frontend knobs (poll
    intervals, page sizes, calendar windows) so they can be retuned from
    the Settings page without a rebuild.
    """
    cfg = app_settings.current()
    return {
        "mode": features.current_mode().value,
        "features": features.enabled_features(),
        "app_name": cfg.app_name,
        "app_tagline": cfg.app_tagline,
        "support_email": cfg.support_email,
        "environment": settings.environment,
        "ui": {
            "system_poll_seconds": cfg.ui_system_poll_seconds,
            "freeze_poll_seconds": cfg.ui_freeze_poll_seconds,
            "query_stale_seconds": cfg.ui_query_stale_seconds,
            "audit_page_size": cfg.ui_audit_page_size,
            "calendar_days_back": cfg.ui_calendar_days_back,
            "calendar_days_ahead": cfg.ui_calendar_days_ahead,
            "freezes_days_back": cfg.ui_freezes_days_back,
            "freezes_days_ahead": cfg.ui_freezes_days_ahead,
            "runner_history_limit": cfg.ui_runner_history_limit,
        },
    }


@router.get("/status")
async def system_status(db: AsyncSession = Depends(get_db), user=Depends(get_current_user)):
    uptime_seconds = round(time.time() - PROCESS_START, 1)
    # ru_maxrss is KB on Linux, bytes on macOS - this app only ships a Linux
    # container image, so KB is the correct interpretation here.
    rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    memory_mb = round(rss_kb / 1024, 1)

    # Single round-trip: five scalar subqueries fused into one statement
    # instead of five sequential COUNT(*) calls, cutting DB overhead on
    # every dashboard poll.
    # Which applications this user's counts speak for.
    #
    # Everyone is auto-enrolled as a *viewer* of every team, so membership
    # alone is the same set for everybody and would make this dashboard
    # identical for all users. Editor access marks the applications a
    # person actually works on - the same rule Notes, Repo Scripts and the
    # Dashboard's due-today list use. Admins deliberately keep the full
    # view; theirs is the account that needs to see across everything.
    #
    # NOTE: the frontend filters the due-today list with this same rule.
    # If you change one, change both, or the page will contradict itself.
    scoped_team_ids: list[int] | None = None
    if role_of(user) != Role.admin:
        scoped_team_ids = list(
            (
                await db.execute(
                    select(TeamMembership.team_id).where(
                        TeamMembership.user_id == user.id, TeamMembership.role == "editor"
                    )
                )
            )
            .scalars()
            .all()
        )
        # A pure viewer owns no applications. Scoping to an empty set would
        # show them zeroes everywhere, which reads as "the system is empty"
        # rather than "you have no applications", so fall back to totals.
        if not scoped_team_ids:
            scoped_team_ids = None

    tasks_count = select(func.count()).select_from(Task)
    trains_count = select(func.count()).select_from(RecurringTask)
    if scoped_team_ids is not None:
        # Tasks reach their team indirectly: Task -> Release -> App -> team.
        tasks_count = (
            tasks_count.join(Release, Release.id == Task.release_id)
            .join(AppEntity, AppEntity.id == Release.app_id)
            .where(AppEntity.team_id.in_(scoped_team_ids))
        )
        trains_count = trains_count.where(RecurringTask.team_id.in_(scoped_team_ids))

    counts_stmt = select(
        tasks_count.correlate(None).scalar_subquery().label("tasks"),
        trains_count.correlate(None).scalar_subquery().label("recurring_trains"),
        select(func.count()).select_from(FreezeWindow).correlate(None).scalar_subquery().label("freeze_windows"),
        # To-do folders/items are a *private* workspace, so these two are
        # scoped to the caller while the release-ops counts above stay
        # global. An unscoped count told every user how many to-dos the
        # whole company had, which is both meaningless on their own
        # dashboard and a small leak of other people's activity.
        select(func.count())
        .select_from(TodoFolder)
        .where(TodoFolder.user_id == user.id)
        .correlate(None)
        .scalar_subquery()
        .label("todo_folders"),
        select(func.count())
        .select_from(TodoItem)
        .join(TodoFolder, TodoFolder.id == TodoItem.folder_id)
        .where(TodoFolder.user_id == user.id)
        .correlate(None)
        .scalar_subquery()
        .label("todo_items"),
    )
    row = (await db.execute(counts_stmt)).one()

    freeze_sync = (await db.execute(select(FreezeSyncStatus).limit(1))).scalar_one_or_none()

    # list_backups() does synchronous Path.glob() + stat(); keep it off the
    # async event loop so it cannot block other requests on a slow FS.
    backups = await asyncio.to_thread(list_backups)
    latest_backup = backups[0] if backups else None

    return {
        "status": "ok",
        "app": settings.app_name,
        "environment": settings.environment,
        "uptime_seconds": uptime_seconds,
        "memory_mb": memory_mb,
        "counts": {
            "tasks": row.tasks,
            "recurring_trains": row.recurring_trains,
            "freeze_windows": row.freeze_windows,
            "todo_folders": row.todo_folders,
            "todo_items": row.todo_items,
        },
        "freeze_sync": {
            "last_run_at": freeze_sync.last_run_at.isoformat() if freeze_sync and freeze_sync.last_run_at else None,
            "last_success_at": freeze_sync.last_success_at.isoformat()
            if freeze_sync and freeze_sync.last_success_at
            else None,
            "success": freeze_sync.success if freeze_sync else None,
        },
        "db_backup": {
            "count": len(backups),
            "latest_file": latest_backup.name if latest_backup else None,
            "latest_at": (
                datetime.fromtimestamp(latest_backup.stat().st_mtime, tz=timezone.utc).isoformat()
                if latest_backup
                else None
            ),
        },
    }


@router.get("/history")
async def request_history(_user=Depends(get_current_user)):
    """One-minute-bucketed request/error counts for the Dashboard's traffic
    sparkline - imported lazily to avoid a circular import with main.py."""
    from app.main import request_history as history

    return list(history)
