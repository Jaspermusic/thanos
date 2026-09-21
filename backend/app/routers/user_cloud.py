"""Every user's own control surface for their own data in a bucket.

The admin's `/api/admin/cloud` routes back up the *deployment*; these back
up **one person**, and every route here is scoped to `me` - the caller's
own row - with no path parameter naming a user. That is deliberate: with
no way to name somebody else, there is no way to read or overwrite
somebody else's archive, so this feature needs no additional permission
checks beyond "you are logged in".

See services/user_sync.py for what an archive contains and why the import
is a merge.
"""

from __future__ import annotations

import tempfile
from dataclasses import asdict
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import User
from app.security import get_current_user
from app.services import user_sync
from app.services.cloud_backup import CloudBackupError
from app.services.user_sync import UserSyncError

router = APIRouter(prefix="/api/cloud/me", tags=["cloud"])


class UserSyncSettingsUpdate(BaseModel):
    bucket_uri: str | None = Field(default=None, max_length=500)
    auto_push: bool | None = None


class PullRequest(BaseModel):
    object_name: str = Field(min_length=1, max_length=200)


def _http(exc: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


@router.get("/status")
async def my_sync_status(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    return await user_sync.state_to_dict(db, user)


@router.put("/settings")
async def update_my_sync_settings(
    payload: UserSyncSettingsUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    state = await user_sync.get_state(db, user)

    if payload.bucket_uri is not None:
        candidate = payload.bucket_uri.strip()
        if candidate:
            # Validated here rather than at push time so a typo is reported
            # while the user is looking at the field, not hours later from
            # a background job nobody is watching.
            try:
                candidate = user_sync.normalize_uri(candidate)
            except CloudBackupError as exc:
                raise _http(exc) from exc
        if candidate != state.bucket_uri:
            state.bucket_uri = candidate
            # The health fields describe the previous destination; keeping
            # them would show a green "last pushed" against a bucket this
            # user has never written to.
            state.last_error = ""
            state.last_object = ""
            state.last_size_bytes = 0
            state.last_push_at = None
            state.last_pull_at = None

    if payload.auto_push is not None:
        state.auto_push = payload.auto_push

    await db.commit()
    return await user_sync.state_to_dict(db, user)


@router.get("/objects")
async def list_my_objects(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    try:
        objects = await user_sync.list_objects(db, user)
    except (UserSyncError, CloudBackupError) as exc:
        raise _http(exc) from exc
    return [asdict(obj) for obj in objects]


@router.post("/push", status_code=201)
async def push_my_data(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    # Temp dir per request: the archive is a local staging file that exists
    # only long enough to be uploaded, and two concurrent pushes from the
    # same account must not write the same path.
    with tempfile.TemporaryDirectory(prefix="thanos-user-sync-") as tmp:
        try:
            return await user_sync.push(db, user, Path(tmp))
        except (UserSyncError, CloudBackupError) as exc:
            raise _http(exc) from exc


@router.post("/pull")
async def pull_my_data(
    payload: PullRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Merge an archive into this deployment. Never deletes or overwrites,
    so there is no confirmation step - running it twice is a no-op."""
    with tempfile.TemporaryDirectory(prefix="thanos-user-sync-") as tmp:
        try:
            counts = await user_sync.pull(db, user, payload.object_name, Path(tmp))
        except (UserSyncError, CloudBackupError) as exc:
            raise _http(exc) from exc
    return counts.as_dict()


@router.post("/check")
async def check_my_bucket(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Prove the credentials can list, write, read and delete - the same
    end-to-end probe the admin panel runs, against this user's folder."""
    try:
        destination = await user_sync.effective_destination(db, user)
        return await user_sync.check_access(destination.uri)
    except (UserSyncError, CloudBackupError) as exc:
        raise _http(exc) from exc


@router.delete("/objects/{name}", status_code=204)
async def delete_my_object(
    name: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    try:
        await user_sync.delete_object(db, user, name)
    except (UserSyncError, CloudBackupError) as exc:
        raise _http(exc) from exc
