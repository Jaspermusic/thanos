"""Read/write the global runtime settings.

Admin-only, and deliberately generic: the endpoint hands the client the
current values, the defaults, and a description of every field, so the
Settings page can render controls for knobs that did not exist when it was
written. Adding a field to `AppSettings` therefore makes it editable in the
UI immediately, with no matching frontend change.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app import features
from app.database import get_db
from app.models.user import User
from app.schemas.app_settings import AppSettings
from app.security import Role, require_role
from app.services import app_settings, audit

router = APIRouter(prefix="/api/settings", tags=["settings"])


def _field_specs() -> list[dict[str, Any]]:
    """A machine-readable description of every setting.

    Lets the frontend build an editor generically (types, bounds, help
    text) instead of hardcoding a widget per field, which is what keeps
    new settings from needing frontend work.
    """
    defaults = AppSettings()
    specs: list[dict[str, Any]] = []

    for name, field in AppSettings.model_fields.items():
        default_value = getattr(defaults, name)
        # Pull numeric bounds out of the Pydantic constraints so the UI can
        # apply the same limits client-side and fail fast, rather than
        # round-tripping to a 422.
        minimum: float | None = None
        maximum: float | None = None
        for meta in field.metadata:
            minimum = getattr(meta, "ge", None) if minimum is None else minimum
            maximum = getattr(meta, "le", None) if maximum is None else maximum

        if isinstance(default_value, bool):
            kind = "boolean"
        elif isinstance(default_value, int):
            kind = "integer"
        elif isinstance(default_value, float):
            kind = "number"
        elif isinstance(default_value, list):
            kind = "string_list"
        elif isinstance(default_value, dict):
            kind = "map"
        else:
            kind = "string"

        specs.append(
            {
                "name": name,
                "kind": kind,
                "default": default_value,
                "description": field.description or "",
                "minimum": minimum,
                "maximum": maximum,
            }
        )
    return specs


def _validation_detail(exc: ValidationError) -> str:
    """Flatten a Pydantic error into one readable line naming each bad field."""
    parts = []
    for err in exc.errors():
        location = ".".join(str(p) for p in err["loc"]) or "(root)"
        parts.append(f"{location}: {err['msg']}")
    return "; ".join(parts) or "Invalid settings"


def _payload(current: AppSettings) -> dict[str, Any]:
    return {
        "settings": current.model_dump(),
        # Only the keys explicitly set, so the UI can show which values are
        # customised versus still tracking their default.
        "overrides": app_settings.stored_overrides(),
        "fields": _field_specs(),
        "features": {
            "all": features.all_features(),
            "enabled": features.enabled_features(),
            # Anything not in here is fixed by the deployment mode and must
            # be rendered read-only.
            "overridable": features.overridable_features(),
            "defaults": sorted(f.value for f in features.default_enabled()),
        },
        "mode": features.current_mode().value,
    }


@router.get("")
async def get_settings(_admin: User = Depends(require_role(Role.admin))):
    return _payload(app_settings.current())


@router.patch("")
async def patch_settings(
    patch: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_role(Role.admin)),
):
    """Apply a partial update.

    Send only the keys you want to change. A `null` value clears that key's
    override, restoring its default. Validation errors surface as a 422
    naming the offending field, and nothing is persisted in that case.
    """
    try:
        updated = await app_settings.update(db, patch, actor=admin.username)
    except ValidationError as exc:
        # Surface the offending field instead of a bare 500. `update()`
        # validates before it writes, so there is nothing to roll back.
        raise HTTPException(status_code=422, detail=_validation_detail(exc)) from exc

    await audit.record(
        db,
        actor=admin.username,
        action="settings.update",
        target="app_settings",
        detail={"keys": sorted(patch)},
    )
    return _payload(updated)


@router.post("/reset")
async def reset_settings(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_role(Role.admin)),
):
    """Drop every override, returning all settings to their defaults."""
    updated = await app_settings.reset(db, actor=admin.username)
    await audit.record(
        db,
        actor=admin.username,
        action="settings.reset",
        target="app_settings",
        detail={},
    )
    return _payload(updated)
