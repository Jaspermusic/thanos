"""Admin-only superpage endpoints: database backup/restore and a couple of
extra safety/diagnostic tools. Everything here requires the site `admin`
role (see `security.require_role`) - there is no team-scoped variant since
these operate on the whole application, not a single team's data.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse

from app import database as db_module
from app.database import get_db
from app.models.team import Team
from app.models.user import User
from app.security import Role, require_role
from app.services import audit, data_partition
from app.services import db_backup as db_backup_module
from app.services.db_backup import delete_backup, list_backups, restore_backup, run_backup

router = APIRouter(prefix="/api/admin", tags=["admin"])


def _backup_info(path) -> dict:
    stat = path.stat()
    return {
        "filename": path.name,
        "size_bytes": stat.st_size,
        "created_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
    }


@router.get("/backups")
async def get_backups(admin: User = Depends(require_role(Role.admin))):
    del admin
    # list_backups() does synchronous Path.glob() + stat(); run in a thread
    # so it cannot block the async event loop on a slow filesystem.
    backups = await asyncio.to_thread(list_backups)
    return [_backup_info(p) for p in backups]


@router.post("/backups", status_code=201)
async def create_backup(db: AsyncSession = Depends(get_db), admin: User = Depends(require_role(Role.admin))):
    result = await run_backup()
    if not result.success:
        raise HTTPException(status_code=500, detail=f"Backup failed: {result.error}")
    await audit.record(db, actor=admin.username, action="admin.backup_created", target=result.path or "")
    backups = await asyncio.to_thread(list_backups)
    return _backup_info(backups[0]) if backups else {"filename": None}


@router.post("/backups/{filename}/restore")
async def restore_from_backup(filename: str, admin: User = Depends(require_role(Role.admin))):
    # Deliberately does NOT take a `db: AsyncSession = Depends(get_db)`
    # session like every other endpoint - FastAPI resolves dependencies
    # (checking out a pooled connection) before the handler body runs, and
    # `restore_backup()` disposes that same pool mid-request while
    # replacing the file underneath it. Reusing a connection checked out
    # from before the swap against the file after the swap is exactly the
    # kind of "works most of the time, corrupts data once in a while" bug
    # this whole feature exists to protect against - so a brand new session
    # is opened only *after* the restore has fully completed, purely to
    # record the audit entry.
    result = await restore_backup(filename)
    if not result.success:
        raise HTTPException(status_code=400, detail=result.error)

    async with db_module.SessionLocal() as db:
        await audit.record(db, actor=admin.username, action="admin.backup_restored", target=filename)
    return {"restored_from": filename}


@router.delete("/backups/{filename}", status_code=204)
async def remove_backup(
    filename: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_role(Role.admin)),
):
    """Delete one snapshot from the backups directory. Unlike restore this
    is an ordinary request - it never swaps the live database file - so it
    can safely use the normal pooled session."""
    result = await delete_backup(filename)
    if not result.success:
        status = 404 if result.error and "not found" in result.error else 400
        raise HTTPException(status_code=status, detail=result.error)
    await audit.record(db, actor=admin.username, action="admin.backup_deleted", target=filename)


@router.get("/integrity-check")
async def integrity_check(admin: User = Depends(require_role(Role.admin))):
    """Runs SQLite's built-in `PRAGMA integrity_check` - a fast, thorough
    self-test of the whole database file (page structure, index
    consistency, etc.), surfaced here so an admin can confirm the live DB
    (or a just-restored one) is healthy without shelling into the server."""
    del admin
    if not db_backup_module._is_sqlite():
        return {"ok": True, "detail": "Not applicable outside SQLite."}
    async with db_module.engine.connect() as conn:
        rows = (await conn.execute(text("PRAGMA integrity_check"))).fetchall()
    messages = [row[0] for row in rows]
    ok = messages == ["ok"]
    return {"ok": ok, "detail": "Database is healthy." if ok else "; ".join(messages)}


@router.get("/storage")
async def storage_usage(admin: User = Depends(require_role(Role.admin))):
    """Live DB file size plus total size of everything under data/backups/
    - cheap disk-usage visibility so an admin notices a runaway backup
    directory (or an unexpectedly huge live DB) before it becomes an
    incident, without needing shell access to the server."""
    del admin

    # All of these are synchronous filesystem calls (Path.glob, stat) that
    # block the event loop on a slow FS — run them in a thread like the
    # other backup endpoints already do.
    def _gather():
        live_path = db_backup_module._live_db_path()
        db_size = live_path.stat().st_size if live_path.exists() else 0
        backups = list_backups()
        backups_size = sum(p.stat().st_size for p in backups)
        return db_size, backups, backups_size

    db_size, backups, backups_size = await asyncio.to_thread(_gather)
    return {
        "live_db_bytes": db_size,
        "backups_dir_bytes": backups_size,
        "backups_dir": str(db_backup_module.BACKUP_DIR),
        "backup_count": len(backups),
        # Which SQLite this host actually has, and therefore how snapshots
        # are being taken. Surfaced because a host too old for VACUUM INTO
        # used to fail backups with an opaque 'near "INTO": syntax error',
        # which looks like an application bug rather than a platform one.
        "sqlite_version": sqlite3.sqlite_version,
        "snapshot_method": ("VACUUM INTO" if db_backup_module.supports_vacuum_into() else "online backup API"),
    }


# --------------------------------------------------------------------------
# Data management: per-team / per-user overview, export, and quarantine.
# See services/data_partition.py's module docstring for why this is a
# *logical* partitioning tool (row-level, scoped by existing team_id/user_id
# columns) rather than physically separate database files.
# --------------------------------------------------------------------------


class QuarantineTeamRequest(BaseModel):
    confirm_name: str


class QuarantineUserRequest(BaseModel):
    confirm_username: str


@router.get("/data/overview")
async def data_overview(db: AsyncSession = Depends(get_db), admin: User = Depends(require_role(Role.admin))):
    del admin
    teams = await data_partition.team_overview(db)
    users = await data_partition.user_overview(db)

    # list_quarantine_exports() + stat() are synchronous filesystem I/O;
    # keep them off the event loop like the backup endpoints do.
    def _quarantine_info():
        return [
            {
                "filename": p.name,
                "size_bytes": p.stat().st_size,
                "created_at": datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc).isoformat(),
            }
            for p in data_partition.list_quarantine_exports()
        ]

    quarantine_exports = await asyncio.to_thread(_quarantine_info)
    return {"teams": teams, "users": users, "quarantine_exports": quarantine_exports}


@router.get("/data/teams/{team_id}/export")
async def export_team(
    team_id: int, db: AsyncSession = Depends(get_db), admin: User = Depends(require_role(Role.admin))
):
    try:
        payload = await data_partition.export_team_data(db, team_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await audit.record(db, actor=admin.username, action="admin.data_export_team", target=payload["team"]["name"])
    filename = f"thanos-team-{payload['team']['key']}-export.json"
    return JSONResponse(content=payload, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/data/users/{user_id}/export")
async def export_user(
    user_id: int, db: AsyncSession = Depends(get_db), admin: User = Depends(require_role(Role.admin))
):
    try:
        payload = await data_partition.export_user_data(db, user_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await audit.record(db, actor=admin.username, action="admin.data_export_user", target=payload["user"]["username"])
    filename = f"thanos-user-{payload['user']['username']}-export.json"
    return JSONResponse(content=payload, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.post("/data/teams/{team_id}/quarantine")
async def quarantine_team(
    team_id: int,
    payload: QuarantineTeamRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_role(Role.admin)),
):
    """Wipes one team's calendar data (apps/releases/tasks/release trains)
    after auto-exporting it to thanos_data/quarantine/. Requires the
    caller to type the team's exact current name as `confirm_name` - a
    lightweight but effective guard against a misclicked button destroying
    a live team's data, on top of this already being an admin-only route."""
    team = await db.get(Team, team_id)
    if team is None:
        raise HTTPException(status_code=404, detail="Team not found")
    if payload.confirm_name.strip() != team.name:
        raise HTTPException(status_code=400, detail="Confirmation text did not match the team's name exactly.")

    result = await data_partition.quarantine_team_data(db, team_id)
    if not result.success:
        raise HTTPException(status_code=400, detail=result.error)
    await audit.record(
        db,
        actor=admin.username,
        action="admin.data_quarantine_team",
        target=team.name,
        detail={"export_path": result.export_path},
    )
    return {"quarantined": True, "export_path": result.export_path}


@router.post("/data/users/{user_id}/quarantine")
async def quarantine_user(
    user_id: int,
    payload: QuarantineUserRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_role(Role.admin)),
):
    """Wipes one user's private notes/to-dos after auto-exporting them to
    thanos_data/quarantine/. Requires the caller to type the user's exact
    current username as `confirm_username`. Does not touch the account,
    role, or team memberships - only their personal notes/to-do content."""
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    if payload.confirm_username.strip() != user.username:
        raise HTTPException(status_code=400, detail="Confirmation text did not match the user's username exactly.")

    result = await data_partition.quarantine_user_data(db, user_id)
    if not result.success:
        raise HTTPException(status_code=400, detail=result.error)
    await audit.record(
        db,
        actor=admin.username,
        action="admin.data_quarantine_user",
        target=user.username,
        detail={"export_path": result.export_path},
    )
    return {"quarantined": True, "export_path": result.export_path}


# --------------------------------------------------------------------------
# Runner: usage report + log/sandbox cleanup
# --------------------------------------------------------------------------


@router.get("/runner/overview")
async def runner_overview(db: AsyncSession = Depends(get_db), admin: User = Depends(require_role(Role.admin))):
    del admin
    from app.services import runner_stats

    return await runner_stats.overview(db)


@router.delete("/runner/logs")
async def delete_runner_logs(
    older_than_days: int,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_role(Role.admin)),
):
    if older_than_days < 0:
        raise HTTPException(status_code=400, detail="older_than_days must be >= 0")

    from app.services import runner_stats

    count, freed = await runner_stats.delete_runner_logs_older_than(db, older_than_days)
    await audit.record(
        db,
        actor=admin.username,
        action="admin.runner_logs_deleted",
        target=f"older_than_days={older_than_days}",
        detail={"rows_deleted": count, "bytes_freed": freed},
    )
    return {"rows_deleted": count, "bytes_freed": freed}


@router.delete("/runner/logs/user/{user_id}")
async def delete_runner_logs_for_user(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_role(Role.admin)),
):
    from app.services import runner_stats

    count, freed = await runner_stats.delete_runner_logs_for_user(db, user_id)
    await audit.record(
        db,
        actor=admin.username,
        action="admin.runner_user_logs_deleted",
        target=str(user_id),
        detail={"rows_deleted": count, "bytes_freed": freed},
    )
    return {"rows_deleted": count, "bytes_freed": freed}


@router.post("/runner/sandboxes/purge")
async def purge_runner_sandboxes(
    max_age_hours: float = 6,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_role(Role.admin)),
):
    if max_age_hours < 0:
        raise HTTPException(status_code=400, detail="max_age_hours must be >= 0")

    from app.services.repo_runner import purge_stale_sandboxes

    max_age_seconds = int(max_age_hours * 3600)
    removed = await asyncio.to_thread(purge_stale_sandboxes, max_age_seconds)
    await audit.record(
        db,
        actor=admin.username,
        action="admin.runner_sandboxes_purged",
        target=f"max_age_hours={max_age_hours}",
        detail={"removed": removed},
    )
    return {"sandboxes_removed": removed}
