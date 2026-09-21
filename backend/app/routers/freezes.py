from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.features import Feature
from app.models.freeze import FreezeSyncStatus
from app.models.user import User
from app.schemas.freeze import FreezeSyncStatusOut, FreezeWindowOut
from app.security import Role, get_current_user, require_feature, require_role
from app.services import app_settings, audit
from app.services.snow_sync import list_freeze_windows, sync_freeze_calendar

router = APIRouter(
    prefix="/api/freezes",
    tags=["freezes"],
    # Whole-router gate: turning Freezes off in Settings makes every
    # endpoint below 404, so the feature is genuinely gone rather than
    # merely hidden in the UI.
    dependencies=[Depends(require_feature(Feature.freezes))],
)


def _as_naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _default_range_start() -> datetime:
    days = app_settings.current().freeze_default_days_back
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)


def _default_range_end() -> datetime:
    days = app_settings.current().freeze_default_days_ahead
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=days)


@router.get("", response_model=list[FreezeWindowOut])
async def get_freezes(
    start: datetime | None = None,
    end: datetime | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    del user
    range_start = _as_naive_utc(start) if start is not None else _default_range_start()
    range_end = _as_naive_utc(end) if end is not None else _default_range_end()
    windows = await list_freeze_windows(db, range_start, range_end)
    return [FreezeWindowOut.model_validate(w) for w in windows]


@router.get("/status", response_model=FreezeSyncStatusOut)
async def get_sync_status(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    status_row = await db.get(FreezeSyncStatus, 1)
    if status_row is None:
        return FreezeSyncStatusOut(
            last_run_at=None, last_success_at=None, success=False, windows_count=0, message="Never synced yet"
        )
    return FreezeSyncStatusOut.model_validate(status_row)


@router.post("/sync", response_model=FreezeSyncStatusOut)
async def trigger_sync(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role(Role.operator)),
):
    status_row = await sync_freeze_calendar(db)
    await audit.record(
        db,
        actor=user.username,
        action="freeze.sync",
        target="servicenow",
        detail={"success": status_row.success, "windows_count": status_row.windows_count},
    )
    return FreezeSyncStatusOut.model_validate(status_row)
