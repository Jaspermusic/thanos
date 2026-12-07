"""Logical per-team / per-user data partitioning tools.

Thanos deliberately keeps everything in one SQLite file (see database.py's
and db_backup.py's docstrings) - physically splitting into separate
database files per user or per team was considered for this app (see the
"split the data" ask that motivated this module) and rejected at this
scale: with a handful of teams, a few dozen users, and the whole live
database comfortably under a megabyte, physical sharding would multiply
migration/backup/cross-team-query complexity (every calendar view, the
admin dashboard, and audit log all read across teams) for no measurable
speed benefit - the entire file already lives in the OS page cache.

What actually delivers the requested benefits - easy backup, easy isolation
of one corrupted team/user's data, and clear tracking - without that
architectural risk is *logical* partitioning: every row already carries a
`team_id` or `user_id` "owner" column (`AppEntity.team_id`,
`RecurringTask.team_id`, `Note.user_id`, `TodoFolder.user_id`), so this
module adds admin tooling that operates on those existing boundaries:

- `data_overview()` - per-team and per-user row counts + last-activity
  timestamps, for an at-a-glance admin dashboard.
- `export_team_data()` / `export_user_data()` - a full JSON dump of exactly
  one team's (or user's) data, downloadable independently of the full-DB
  backup (see routers/admin.py's data endpoints).
- `quarantine_team_data()` / `quarantine_user_data()` - safely wipes just
  one team's (or one user's) data: it always exports first (into
  `thanos_data/quarantine/`, never overwritten), so nothing is ever
  destroyed without a recoverable copy, then deletes only that scope's
  rows. The Team/User row itself and its memberships/account are left
  intact - this clears out *corrupted content*, it doesn't delete the team
  or the person (those already have their own dedicated delete flows in
  routers/teams.py and routers/auth.py).
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.note import Note
from app.models.recurring import OccurrenceOverride, RecurrenceRule, RecurringTask
from app.models.task import AppEntity, Release, Task
from app.models.team import Team
from app.models.todo import TodoFolder, TodoItem
from app.models.user import User


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


# --------------------------------------------------------------------------
# Overview (admin dashboard)
# --------------------------------------------------------------------------


async def team_overview(db: AsyncSession) -> list[dict[str, Any]]:
    """One row per team: app/release/task/release-train counts and the
    most recent task activity, so an admin can spot a team whose data
    looks stale, empty, or unexpectedly huge at a glance."""
    teams = (await db.execute(select(Team).order_by(Team.name))).scalars().all()
    out = []
    for team in teams:
        app_count = await db.scalar(select(func.count(AppEntity.id)).where(AppEntity.team_id == team.id))
        release_count = await db.scalar(
            select(func.count(Release.id))
            .join(AppEntity, AppEntity.id == Release.app_id)
            .where(AppEntity.team_id == team.id)
        )
        task_count = await db.scalar(
            select(func.count(Task.id))
            .join(Release, Release.id == Task.release_id)
            .join(AppEntity, AppEntity.id == Release.app_id)
            .where(AppEntity.team_id == team.id)
        )
        last_activity = await db.scalar(
            select(func.max(Task.updated_at))
            .join(Release, Release.id == Task.release_id)
            .join(AppEntity, AppEntity.id == Release.app_id)
            .where(AppEntity.team_id == team.id)
        )
        train_count = await db.scalar(select(func.count(RecurringTask.id)).where(RecurringTask.team_id == team.id))
        out.append(
            {
                "team_id": team.id,
                "team_key": team.key,
                "team_name": team.name,
                "apps": app_count or 0,
                "releases": release_count or 0,
                "tasks": task_count or 0,
                "release_trains": train_count or 0,
                "last_activity": _iso(last_activity),
            }
        )
    return out


async def user_overview(db: AsyncSession) -> list[dict[str, Any]]:
    """One row per user: their private notes/to-do counts and most recent
    activity across either, so an admin can see whose personal workspace
    is empty, active, or suspiciously large."""
    users = (await db.execute(select(User).order_by(User.username))).scalars().all()
    out = []
    for user in users:
        note_count = await db.scalar(select(func.count(Note.id)).where(Note.user_id == user.id))
        note_last = await db.scalar(select(func.max(Note.updated_at)).where(Note.user_id == user.id))
        folder_count = await db.scalar(select(func.count(TodoFolder.id)).where(TodoFolder.user_id == user.id))
        item_count = await db.scalar(
            select(func.count(TodoItem.id))
            .join(TodoFolder, TodoFolder.id == TodoItem.folder_id)
            .where(TodoFolder.user_id == user.id)
        )
        item_last = await db.scalar(
            select(func.max(TodoItem.updated_at))
            .join(TodoFolder, TodoFolder.id == TodoItem.folder_id)
            .where(TodoFolder.user_id == user.id)
        )
        last_candidates = [t for t in (note_last, item_last) if t is not None]
        out.append(
            {
                "user_id": user.id,
                "username": user.username,
                "role": user.role,
                "notes": note_count or 0,
                "todo_folders": folder_count or 0,
                "todo_items": item_count or 0,
                "last_activity": _iso(max(last_candidates)) if last_candidates else None,
            }
        )
    return out


# --------------------------------------------------------------------------
# Export (read-only JSON snapshot of one team/user's data)
# --------------------------------------------------------------------------


async def export_team_data(db: AsyncSession, team_id: int) -> dict[str, Any]:
    team = await db.get(Team, team_id)
    if team is None:
        raise ValueError(f"Team {team_id} not found")

    apps = (await db.execute(select(AppEntity).where(AppEntity.team_id == team_id))).scalars().all()
    app_ids = [a.id for a in apps]
    releases = (await db.execute(select(Release).where(Release.app_id.in_(app_ids)))).scalars().all() if app_ids else []
    release_ids = [r.id for r in releases]
    tasks = (
        (await db.execute(select(Task).where(Task.release_id.in_(release_ids)))).scalars().all() if release_ids else []
    )
    trains = (await db.execute(select(RecurringTask).where(RecurringTask.team_id == team_id))).scalars().all()
    train_ids = [t.id for t in trains]
    rules = (
        (await db.execute(select(RecurrenceRule).where(RecurrenceRule.recurring_task_id.in_(train_ids))))
        .scalars()
        .all()
        if train_ids
        else []
    )
    overrides = (
        (await db.execute(select(OccurrenceOverride).where(OccurrenceOverride.recurring_task_id.in_(train_ids))))
        .scalars()
        .all()
        if train_ids
        else []
    )

    return {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "export_kind": "team",
        "team": {
            "id": team.id,
            "key": team.key,
            "name": team.name,
            "description": team.description,
            "color": team.color,
        },
        "apps": [{"id": a.id, "name": a.name, "description": a.description} for a in apps],
        "releases": [{"id": r.id, "app_id": r.app_id, "name": r.name} for r in releases],
        "tasks": [
            {
                "id": t.id,
                "release_id": t.release_id,
                "title": t.title,
                "due_date": t.due_date.isoformat() if t.due_date else None,
                "position": t.position,
                "environment": t.environment,
                "status": t.status,
                "is_skipped": t.is_skipped,
                "owner": t.owner,
                "cr_number": t.cr_number,
                "notes": t.notes,
                "script_ref": t.script_ref,
                "script_params": t.script_params,
                "created_at": _iso(t.created_at),
                "updated_at": _iso(t.updated_at),
            }
            for t in tasks
        ],
        "release_trains": [
            {
                "id": rt.id,
                "key": rt.key,
                "app_name": rt.app_name,
                "title_template": rt.title_template,
                "start_number": rt.start_number,
                "environment": rt.environment,
                "owner": rt.owner,
                "script_ref": rt.script_ref,
                "script_params": rt.script_params,
                "end_date": rt.end_date.isoformat() if rt.end_date else None,
            }
            for rt in trains
        ],
        "recurrence_rules": [
            {
                "id": r.id,
                "recurring_task_id": r.recurring_task_id,
                "effective_from": r.effective_from.isoformat(),
                "interval_weeks": r.interval_weeks,
                "start_number": r.start_number,
            }
            for r in rules
        ],
        "occurrence_overrides": [
            {
                "id": o.id,
                "recurring_task_id": o.recurring_task_id,
                "occurrence_date": o.occurrence_date.isoformat(),
                "title": o.title,
                "status": o.status,
                "notes": o.notes,
                "cr_number": o.cr_number,
                "skipped": o.skipped,
                "position": o.position,
                "override_date": o.override_date.isoformat() if o.override_date else None,
            }
            for o in overrides
        ],
    }


async def export_user_data(db: AsyncSession, user_id: int) -> dict[str, Any]:
    user = await db.get(User, user_id)
    if user is None:
        raise ValueError(f"User {user_id} not found")

    notes = (await db.execute(select(Note).where(Note.user_id == user_id))).scalars().all()
    folders = (await db.execute(select(TodoFolder).where(TodoFolder.user_id == user_id))).scalars().all()
    folder_ids = [f.id for f in folders]
    items = (
        (await db.execute(select(TodoItem).where(TodoItem.folder_id.in_(folder_ids)))).scalars().all()
        if folder_ids
        else []
    )

    return {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "export_kind": "user",
        "user": {"id": user.id, "username": user.username, "role": user.role},
        "notes": [
            {
                "id": n.id,
                "title": n.title,
                "content": n.content,
                "tags": n.tags,
                "is_pinned": n.is_pinned,
                "created_at": _iso(n.created_at),
                "updated_at": _iso(n.updated_at),
            }
            for n in notes
        ],
        "todo_folders": [
            {
                "id": f.id,
                "parent_id": f.parent_id,
                "name": f.name,
                "color": f.color,
                "state": f.state,
                "position": f.position,
            }
            for f in folders
        ],
        "todo_items": [
            {
                "id": i.id,
                "folder_id": i.folder_id,
                "title": i.title,
                "notes": i.notes,
                "deadline": i.deadline.isoformat() if i.deadline else None,
                "done": i.done,
                "is_favorite": i.is_favorite,
                "position": i.position,
            }
            for i in items
        ],
    }


# --------------------------------------------------------------------------
# Quarantine (export-then-delete, always recoverable)
# --------------------------------------------------------------------------


@dataclass
class QuarantineResult:
    success: bool
    export_path: str | None = None
    error: str | None = None


async def _write_quarantine_file(prefix: str, scope_id: int, payload: dict[str, Any]) -> Path:
    """Serialize an export to disk off the event loop.

    A team's whole calendar history can be megabytes of JSON; both the
    `json.dumps` and the write are blocking, and this runs inside a
    request. It is also written to a temp file and renamed, so a crash
    mid-write can never leave a half-written export that looks valid -
    this file is the only copy of data we are about to delete.
    """
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    dest = settings.quarantine_dir / f"{prefix}-{scope_id}-{stamp}.json"

    def _write() -> Path:
        settings.quarantine_dir.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".json.partial")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, dest)
        return dest

    return await asyncio.to_thread(_write)


async def quarantine_team_data(db: AsyncSession, team_id: int) -> QuarantineResult:
    """Exports the team's data to `thanos_data/quarantine/`, then deletes
    every app/release/task and release-train (with its rules/overrides)
    belonging to it. The Team row and its member roster are left alone -
    this resets a team's *calendar content* back to empty, it does not
    remove the team itself (use `DELETE /api/teams/{id}` for that, which
    already refuses to run while any data still exists - this is precisely
    how an admin clears that blocker for a team whose data is corrupted)."""
    try:
        payload = await export_team_data(db, team_id)
    except ValueError as exc:
        return QuarantineResult(success=False, error=str(exc))

    export_path = await _write_quarantine_file("team", team_id, payload)

    apps = (await db.execute(select(AppEntity).where(AppEntity.team_id == team_id))).scalars().all()
    for app in apps:
        await db.delete(app)  # cascades to releases -> tasks
    trains = (await db.execute(select(RecurringTask).where(RecurringTask.team_id == team_id))).scalars().all()
    for train in trains:
        await db.delete(train)  # cascades to rules/overrides
    await db.commit()

    return QuarantineResult(success=True, export_path=str(export_path))


async def quarantine_user_data(db: AsyncSession, user_id: int) -> QuarantineResult:
    """Exports the user's private notes/to-dos to `thanos_data/quarantine/`,
    then deletes them. The User account itself, their site role, and their
    team memberships are untouched - this clears out a corrupted personal
    workspace, it does not deactivate or delete the account (see
    routers/auth.py for that)."""
    try:
        payload = await export_user_data(db, user_id)
    except ValueError as exc:
        return QuarantineResult(success=False, error=str(exc))

    export_path = await _write_quarantine_file("user", user_id, payload)

    notes = (await db.execute(select(Note).where(Note.user_id == user_id))).scalars().all()
    for note in notes:
        await db.delete(note)
    folders = (
        (await db.execute(select(TodoFolder).where(TodoFolder.user_id == user_id, TodoFolder.parent_id.is_(None))))
        .scalars()
        .all()
    )
    for folder in folders:
        await db.delete(folder)  # cascades to children + items
    await db.commit()

    return QuarantineResult(success=True, export_path=str(export_path))


def list_quarantine_exports() -> list[Path]:
    if not settings.quarantine_dir.exists():
        return []
    return sorted(settings.quarantine_dir.glob("*.json"), reverse=True)
