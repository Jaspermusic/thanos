"""Global runtime settings: load, cache, update.

The cache is the important part. `AppSettings` is consulted on hot paths
(every scheduler tick, every freeze query, the feature check on a large
share of requests), and it changes perhaps a handful of times in the
lifetime of an install. Reading the row from the database on every access
would be a lot of queries to learn something that almost never changes, so
the row is read once at startup and kept in a module-level variable that
`current()` returns synchronously.

Keeping `current()` synchronous is what lets `features.is_enabled()` stay
synchronous too, which in turn is what keeps the feature check usable from
plain (non-async) code and from FastAPI dependencies without ceremony.

Writes go through `update()`, which is the only place allowed to mutate
the cache. It validates, persists, refreshes the cache, republishes the
feature overrides, and then re-applies anything that has to be pushed
somewhere else to take effect (currently: the scheduler's job timings).
"""

from __future__ import annotations

import asyncio

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app import features
from app.models.app_setting import SINGLETON_ID, AppSetting
from app.schemas.app_settings import AppSettings

log = structlog.get_logger()

# The live settings. `None` means "not loaded yet"; `current()` falls back
# to pure defaults in that case so that anything reading settings before
# startup finishes (or inside a test that never called load()) gets sane
# values instead of an exception.
_cache: AppSettings | None = None

# The raw, explicitly-set keys backing `_cache`. Kept separately so that
# `update()` can merge a partial patch onto what was actually stored,
# rather than onto a full snapshot of defaults - see the model docstring
# for why that distinction matters.
_stored: dict = {}

# Serialises the read-merge-validate-write-publish sequence in `update()`
# and `reset()`. Both suspend at `await` points between reading `_stored`
# and committing, so without this two concurrent admin saves interleave:
# each merges its patch onto the same stale snapshot, and whichever
# commits second overwrites the other's change - silently, with both
# admins seeing a success. Cheap to hold: settings are written by hand,
# perhaps a handful of times in an install's life.
_write_lock = asyncio.Lock()


def current() -> AppSettings:
    """The live settings. Never raises; falls back to defaults."""
    if _cache is None:
        return AppSettings()
    return _cache


def stored_overrides() -> dict:
    """Only the keys that have been explicitly set, as stored."""
    return dict(_stored)


def _publish(value: AppSettings, raw: dict) -> None:
    """Point the module cache at a new value and fan out its side effects."""
    global _cache, _stored
    _cache = value
    _stored = dict(raw)
    features.set_overrides(value.features)


def _drop_retired(raw: dict) -> dict:
    """Strip keys and feature names this version no longer knows about.

    Settings get removed over time (e.g. the Runner's retention, sandbox and
    execution-limit knobs, and the `runner` feature switch). A row written
    by an older version still carries them, and since the model forbids
    unknown keys they would otherwise invalidate the *whole* row and throw
    away every still-valid customisation along with the dead ones.
    """
    known = set(AppSettings.model_fields)
    retired = sorted(set(raw) - known)
    clean = {key: value for key, value in raw.items() if key in known}
    toggles = clean.get("features")
    if isinstance(toggles, dict):
        known_features = {f.value for f in features.Feature}
        retired_features = sorted(set(toggles) - known_features)
        if retired_features:
            clean["features"] = {name: on for name, on in toggles.items() if name in known_features}
            retired.extend(f"features.{name}" for name in retired_features)
    if retired:
        log.info("app_settings.retired_keys_ignored", keys=retired)
    return clean


def _coerce(raw: dict) -> tuple[AppSettings, dict]:
    """Validate a raw dict, falling back to defaults if it is unusable.

    A row that fails validation - written by a newer version, hand-edited,
    or left behind by a removed setting - must not stop the app booting.
    The bad values are logged and dropped in favour of defaults, which is
    recoverable (the operator re-saves from the Settings page); refusing to
    start is not.
    """
    raw = _drop_retired(raw)
    try:
        return AppSettings(**raw), raw
    except Exception as exc:  # noqa: BLE001 - any validation problem is handled the same way
        log.error("app_settings.invalid_row_ignored", error=str(exc))
        return AppSettings(), {}


async def load(db: AsyncSession) -> AppSettings:
    """Read the settings row into the cache. Call once during startup."""
    row = await db.get(AppSetting, SINGLETON_ID)
    raw = dict(row.data) if row and isinstance(row.data, dict) else {}
    value, clean_raw = _coerce(raw)
    _publish(value, clean_raw)
    log.info("app_settings.loaded", overrides=sorted(clean_raw), features=features.enabled_features())
    return value


async def update(db: AsyncSession, patch: dict, actor: str = "") -> AppSettings:
    """Merge `patch` into the stored settings and make it live.

    Partial by design: the caller sends only the keys it wants to change,
    and everything else keeps whatever it had (including "still tracking
    the default"). Passing an explicit `None` for a key removes the
    override, restoring that field to its default - which is how the
    Settings page's per-field reset works.

    Raises `pydantic.ValidationError` for an invalid patch, which the
    router turns into a 422 with the offending field named. Nothing is
    persisted and the cache is untouched when that happens.
    """
    async with _write_lock:
        merged = dict(_stored)
        for key, value in patch.items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value

        # Validate *before* touching the database, so a rejected patch
        # leaves no trace.
        validated = AppSettings(**merged)

        row = await db.get(AppSetting, SINGLETON_ID)
        if row is None:
            row = AppSetting(id=SINGLETON_ID, data=merged, updated_by=actor)
            db.add(row)
        else:
            row.data = merged
            row.updated_by = actor
        await db.commit()

        _publish(validated, merged)
        log.info("app_settings.updated", actor=actor, keys=sorted(patch))

    await _apply_side_effects()
    return validated


async def reset(db: AsyncSession, actor: str = "") -> AppSettings:
    """Drop every override, returning all settings to their defaults."""
    async with _write_lock:
        row = await db.get(AppSetting, SINGLETON_ID)
        if row is not None:
            row.data = {}
            row.updated_by = actor
            await db.commit()

        value = AppSettings()
        _publish(value, {})
        log.info("app_settings.reset", actor=actor)

    await _apply_side_effects()
    return value


async def _apply_side_effects() -> None:
    """Push freshly-changed settings into subsystems that cached them.

    The scheduler builds its triggers from settings when it starts, so a
    changed cron hour or a feature being switched off means its jobs have
    to be rebuilt - otherwise the new cadence would not take effect until
    the next restart, defeating the point of a runtime setting.

    Imported lazily: the scheduler imports plenty of services which in turn
    read settings, so a module-level import here would be circular.
    Failures are logged rather than raised - the settings *were* saved
    successfully, and losing the reschedule is a much smaller problem than
    making the save appear to have failed.
    """
    try:
        from app.services.scheduler import resync_jobs

        await resync_jobs()
    except Exception as exc:  # noqa: BLE001 - never fail a save over this
        log.error("app_settings.reschedule_failed", error=str(exc))
