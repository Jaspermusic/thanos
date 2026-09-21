"""Admin-only control surface for the off-site (GCS bucket) backup.

Deliberately gives the admin *complete* control from the UI - configure the
destination and cadence, run a backup now, list what's in the bucket,
download any archive to their own machine, restore any of them, and delete
the ones they don't want - because the whole point of the feature is that
recovering the system must not require shell access to a server that may
not exist any more. See services/cloud_backup.py for the design rationale.

Every route requires the site `admin` role, and every mutating route writes
an audit entry: these are the most destructive buttons in the app.
"""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import asdict
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app import database as db_module
from app.database import get_db
from app.models.user import User
from app.security import Role, require_role
from app.services import audit, cloud_backup
from app.services.cloud_backup import CloudBackupError

router = APIRouter(prefix="/api/admin/cloud", tags=["admin"])


class CloudSettingsUpdate(BaseModel):
    enabled: bool | None = None
    bucket_uri: str | None = None
    interval_hours: int | None = Field(
        default=None, ge=cloud_backup.MIN_INTERVAL_HOURS, le=cloud_backup.MAX_INTERVAL_HOURS
    )
    keep: int | None = Field(default=None, ge=cloud_backup.MIN_KEEP, le=cloud_backup.MAX_KEEP)


class RestoreRequest(BaseModel):
    # Typing the archive name back is the same guard the team/user
    # quarantine tools use: this replaces every row in the database, so it
    # must not be reachable by one misclick.
    confirm_object: str


def _http(exc: CloudBackupError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


@router.get("/status")
async def cloud_status(db: AsyncSession = Depends(get_db), admin: User = Depends(require_role(Role.admin))):
    del admin
    state = await cloud_backup.get_state(db)
    return cloud_backup.state_to_dict(state)


@router.put("/settings")
async def update_cloud_settings(
    payload: CloudSettingsUpdate,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_role(Role.admin)),
):
    state = await cloud_backup.get_state(db)
    changes: dict[str, object] = {}

    if payload.bucket_uri is not None:
        try:
            normalized = cloud_backup.normalize_uri(payload.bucket_uri)
        except CloudBackupError as exc:
            raise _http(exc) from exc
        if normalized != state.bucket_uri:
            changes["bucket_uri"] = normalized
            state.bucket_uri = normalized
            # Ownership is per-destination. Repointing at a different folder
            # means this deployment has not established any claim there, so
            # the first-push emptiness check must run again - otherwise the
            # guard could be side-stepped simply by editing the setting.
            state.claimed_uri = ""
    if payload.enabled is not None and payload.enabled != state.enabled:
        changes["enabled"] = payload.enabled
        state.enabled = payload.enabled
    if payload.interval_hours is not None and payload.interval_hours != state.interval_hours:
        changes["interval_hours"] = payload.interval_hours
        state.interval_hours = payload.interval_hours
    if payload.keep is not None and payload.keep != state.keep:
        changes["keep"] = payload.keep
        state.keep = payload.keep

    if changes:
        state.updated_by = admin.username
        await db.commit()
        await db.refresh(state)
        await audit.record(
            db, actor=admin.username, action="admin.cloud_backup_settings", target=state.bucket_uri, detail=changes
        )
        # Applied immediately rather than at the next restart - an admin who
        # just switched the cadence to hourly because something is wrong
        # should not have to bounce the process for it to take effect.
        from app.services.scheduler import sync_cloud_backup_job

        await sync_cloud_backup_job()

    return cloud_backup.state_to_dict(state)


@router.get("/objects")
async def list_cloud_objects(db: AsyncSession = Depends(get_db), admin: User = Depends(require_role(Role.admin))):
    del admin
    state = await cloud_backup.get_state(db)
    try:
        objects = await cloud_backup.list_objects(state.bucket_uri)
    except CloudBackupError as exc:
        raise _http(exc) from exc
    return [asdict(obj) for obj in objects]


@router.post("/push", status_code=201)
async def push_now(db: AsyncSession = Depends(get_db), admin: User = Depends(require_role(Role.admin))):
    try:
        result = await cloud_backup.push(db, actor=admin.username, trigger="manual")
    except CloudBackupError as exc:
        raise _http(exc) from exc
    await audit.record(db, actor=admin.username, action="admin.cloud_backup_pushed", target=result.object_name)
    return asdict(result)


@router.post("/check")
async def check_bucket_access(db: AsyncSession = Depends(get_db), admin: User = Depends(require_role(Role.admin))):
    del admin
    state = await cloud_backup.get_state(db)
    try:
        return await cloud_backup.check_access(state.bucket_uri)
    except CloudBackupError as exc:
        raise _http(exc) from exc


@router.get("/objects/{name}/download")
async def download_cloud_object(
    name: str,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_role(Role.admin)),
):
    """Stream one archive straight to the admin's browser - the "get a copy
    of everything onto my laptop before I try something risky" escape
    hatch, which needs no gcloud install on their machine."""
    state = await cloud_backup.get_state(db)
    # Held open until the response has been sent, then removed. FileResponse
    # streams lazily, so deleting inline would race the download.
    tmp_dir = tempfile.mkdtemp(prefix="thanos-cloud-dl-")
    background_tasks.add_task(_cleanup_dir, tmp_dir)
    try:
        local = await cloud_backup.download_object(
            state.bucket_uri, name, Path(tmp_dir) / cloud_backup.validate_object_name(name)
        )
    except CloudBackupError as exc:
        raise _http(exc) from exc
    await audit.record(db, actor=admin.username, action="admin.cloud_backup_downloaded", target=name)
    # FastAPI attaches the declared BackgroundTasks to the response itself,
    # so the temp dir is removed once the file has finished streaming.
    return FileResponse(local, media_type="application/gzip", filename=local.name)


def _cleanup_dir(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)


@router.post("/objects/{name}/restore")
async def restore_from_cloud(name: str, payload: RestoreRequest, admin: User = Depends(require_role(Role.admin))):
    """Replace the live database with the contents of a bucket archive.

    Like the local restore endpoint, this deliberately does NOT take a
    `db: AsyncSession = Depends(get_db)` - FastAPI checks a pooled
    connection out before the handler body runs, and the restore disposes
    that pool while swapping the database file underneath it. The audit
    entry is written from a fresh session afterwards.
    """
    try:
        validated = cloud_backup.validate_object_name(name)
        if payload.confirm_object.strip() != validated:
            raise CloudBackupError("Confirmation text did not match the archive name exactly.")

        async with db_module.SessionLocal() as db:
            state = await cloud_backup.get_state(db)
            bucket_uri = state.bucket_uri

        result = await cloud_backup.pull_and_restore(bucket_uri, validated)
    except CloudBackupError as exc:
        raise _http(exc) from exc

    async with db_module.SessionLocal() as db:
        await audit.record(
            db,
            actor=admin.username,
            action="admin.cloud_backup_restored",
            target=result.object_name,
            detail={"local_snapshot": result.local_snapshot, "manifest": result.manifest},
        )
    return asdict(result)


@router.post("/restore-latest")
async def restore_latest_from_cloud(payload: RestoreRequest, admin: User = Depends(require_role(Role.admin))):
    """The new-server path: pull whatever the newest archive is without
    needing to know its name. Same no-session rule as above."""
    try:
        async with db_module.SessionLocal() as db:
            state = await cloud_backup.get_state(db)
            bucket_uri = state.bucket_uri

        name = await cloud_backup.latest_object_name(bucket_uri)
        if payload.confirm_object.strip().lower() != "restore":
            raise CloudBackupError("Type RESTORE to confirm replacing the live database.")
        result = await cloud_backup.pull_and_restore(bucket_uri, name)
    except CloudBackupError as exc:
        raise _http(exc) from exc

    async with db_module.SessionLocal() as db:
        await audit.record(
            db,
            actor=admin.username,
            action="admin.cloud_backup_restored",
            target=result.object_name,
            detail={"local_snapshot": result.local_snapshot, "latest": True},
        )
    return asdict(result)


@router.delete("/objects/{name}", status_code=204)
async def delete_cloud_object(
    name: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_role(Role.admin)),
):
    state = await cloud_backup.get_state(db)
    try:
        await cloud_backup.delete_object(state.bucket_uri, name)
    except CloudBackupError as exc:
        raise _http(exc) from exc
    await audit.record(db, actor=admin.username, action="admin.cloud_backup_deleted", target=name)
