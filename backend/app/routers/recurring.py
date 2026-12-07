from __future__ import annotations

import re
from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.features import Feature
from app.models.recurring import OccurrenceOverride, RecurrenceRule, RecurringTask
from app.models.team import Team
from app.models.user import User
from app.schemas.recurring import (
    DEFAULT_RECURRING_APP_NAME,
    OccurrenceOut,
    OverrideIn,
    RecurrenceRuleIn,
    RecurrenceRuleOut,
    RecurringTaskCreate,
    RecurringTaskOut,
    RecurringTaskUpdate,
)
from app.security import assert_can_edit_team, get_current_user, require_feature
from app.services import audit
from app.services.recurrence_engine import generate_occurrences

router = APIRouter(
    prefix="/api/recurring",
    tags=["recurring"],
    # Optional section: switching it off in Settings must remove the
    # endpoints too, not just hide the page.
    dependencies=[Depends(require_feature(Feature.release_trains))],
)


async def _load(db: AsyncSession, key: str) -> RecurringTask:
    result = await db.execute(
        select(RecurringTask)
        .options(selectinload(RecurringTask.rules), selectinload(RecurringTask.overrides))
        .where(RecurringTask.key == key)
        .execution_options(populate_existing=True)
    )
    rt = result.scalar_one_or_none()
    if rt is None:
        raise HTTPException(status_code=404, detail="Recurring task not found")
    return rt


def _slugify_title_template(value: str) -> str:
    stripped = re.sub(r"\{[^}]*\}", " ", value)
    slug = re.sub(r"[^a-z0-9]+", "-", stripped.lower()).strip("-")
    return slug or "release-train"


async def _generate_unique_key(db: AsyncSession, value: str) -> str:
    base = _slugify_title_template(value)
    candidate = base
    suffix = 2
    while await db.scalar(select(RecurringTask.id).where(RecurringTask.key == candidate).limit(1)) is not None:
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def _to_out(rt: RecurringTask) -> RecurringTaskOut:
    return RecurringTaskOut(
        id=rt.id,
        key=rt.key,
        team_id=rt.team_id,
        app_name=rt.app_name,
        title_template=rt.title_template,
        start_number=rt.start_number,
        environment=rt.environment,
        owner=rt.owner,
        script_ref=rt.script_ref,
        script_params=rt.script_params or {},
        end_date=rt.end_date,
        rules=[
            RecurrenceRuleOut(
                id=r.id, effective_from=r.effective_from, interval_weeks=r.interval_weeks, start_number=r.start_number
            )
            for r in sorted(rt.rules, key=lambda r: r.effective_from)
        ],
    )


@router.get("", response_model=list[RecurringTaskOut])
async def list_recurring(
    team_id: int | None = None, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
):
    del user
    stmt = select(RecurringTask).options(selectinload(RecurringTask.rules))
    if team_id is not None:
        stmt = stmt.where(RecurringTask.team_id == team_id)
    result = await db.execute(stmt.order_by(RecurringTask.id))
    return [_to_out(rt) for rt in result.scalars().all()]


@router.post("", response_model=RecurringTaskOut, status_code=201)
async def create_recurring(
    payload: RecurringTaskCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    from app.features import is_local
    from app.seed import LOCAL_TEAM_KEY

    team_id = payload.team_id
    if team_id is None:
        if not is_local():
            raise HTTPException(status_code=422, detail="team_id is required")
        result = await db.execute(select(Team).where(Team.key == LOCAL_TEAM_KEY))
        local_team = result.scalar_one_or_none()
        if local_team is None:
            raise HTTPException(
                status_code=500,
                detail="Local workspace not provisioned — ensure_local_workspace must run at startup",
            )
        team_id = local_team.id
    team = await db.get(Team, team_id)
    if team is None:
        raise HTTPException(status_code=404, detail="Team not found")
    await assert_can_edit_team(db, user, team_id)
    key = await _generate_unique_key(db, payload.key or payload.title_template)
    rt = RecurringTask(
        key=key,
        team_id=team_id,
        app_name=payload.app_name or DEFAULT_RECURRING_APP_NAME,
        title_template=payload.title_template,
        start_number=payload.start_number,
        environment=payload.environment,
        owner=payload.owner,
        script_ref=payload.script_ref,
        script_params=payload.script_params,
        end_date=payload.end_date,
    )
    db.add(rt)
    await db.flush()
    db.add(
        RecurrenceRule(
            recurring_task_id=rt.id,
            effective_from=payload.first_rule.effective_from,
            interval_weeks=payload.first_rule.interval_weeks,
        )
    )
    await db.commit()

    rt = await _load(db, key)
    await audit.record(db, actor=user.username, action="recurring.create", target=key)
    return _to_out(rt)


@router.patch("/{key}", response_model=RecurringTaskOut)
async def update_recurring(
    key: str,
    payload: RecurringTaskUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Edit the release train's own definition mid-flight - title template,
    app name, environment, owner, attached script, or end date. Only fields
    actually present in the request are changed (`exclude_unset`), so a
    partial payload never blanks out other fields. Changing `start_number`
    re-numbers every occurrence (past and future) from that point in the
    sequence - everything else only affects future rendering."""
    rt = await _load(db, key)
    await assert_can_edit_team(db, user, rt.team_id)
    updates = payload.model_dump(exclude_unset=True)
    if updates.get("script_params") is None and "script_params" in updates:
        updates["script_params"] = {}
    if not updates:
        raise HTTPException(status_code=400, detail="No fields provided to update")
    for field, value in updates.items():
        setattr(rt, field, value)
    await db.commit()

    rt = await _load(db, key)
    await audit.record(db, actor=user.username, action="recurring.update", target=key, detail=updates)
    return _to_out(rt)


@router.post("/{key}/rules", response_model=RecurringTaskOut)
async def add_rule(
    key: str,
    payload: RecurrenceRuleIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    rt = await _load(db, key)
    await assert_can_edit_team(db, user, rt.team_id)
    for rule in list(rt.rules):
        if rule.effective_from == payload.effective_from:
            await db.delete(rule)
    await db.flush()
    db.add(
        RecurrenceRule(
            recurring_task_id=rt.id,
            effective_from=payload.effective_from,
            interval_weeks=payload.interval_weeks,
            start_number=payload.start_number,
        )
    )
    await db.commit()

    rt = await _load(db, key)
    await audit.record(
        db,
        actor=user.username,
        action="recurring.add_rule",
        target=key,
        detail={
            "effective_from": str(payload.effective_from),
            "interval_weeks": payload.interval_weeks,
            "start_number": payload.start_number,
        },
    )
    return _to_out(rt)


@router.delete("/{key}/rules/{rule_id}", response_model=RecurringTaskOut)
async def delete_rule(
    key: str,
    rule_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Remove a cadence-change rule added by mistake. A train must always
    keep at least one rule (the original cadence), so the last remaining
    rule can't be deleted - delete the whole train instead if it's no
    longer needed."""
    rt = await _load(db, key)
    await assert_can_edit_team(db, user, rt.team_id)
    if len(rt.rules) <= 1:
        raise HTTPException(status_code=400, detail="A release train must keep at least one cadence rule")
    rule = next((r for r in rt.rules if r.id == rule_id), None)
    if rule is None:
        raise HTTPException(status_code=404, detail="Rule not found")
    await db.delete(rule)
    await db.commit()

    rt = await _load(db, key)
    await audit.record(db, actor=user.username, action="recurring.delete_rule", target=key, detail={"rule_id": rule_id})
    return _to_out(rt)


@router.post("/{key}/overrides")
async def set_override(
    key: str,
    payload: OverrideIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Create or update a per-occurrence exception - reschedule (via
    `override_date`), rename, add/edit CR number or notes, mark status, or
    skip a single occurrence, without touching any other occurrence or the
    train's own cadence definition. Only fields actually present in the
    request are applied (`exclude_unset`) - e.g. saving just `notes` will
    never wipe out a `title` or `cr_number` set in an earlier edit."""
    rt = await _load(db, key)
    await assert_can_edit_team(db, user, rt.team_id)
    updates = payload.model_dump(exclude_unset=True, exclude={"occurrence_date"})
    existing = next((o for o in rt.overrides if o.occurrence_date == payload.occurrence_date), None)
    if existing:
        for field, value in updates.items():
            setattr(existing, field, value)
    else:
        db.add(
            OccurrenceOverride(
                recurring_task_id=rt.id,
                occurrence_date=payload.occurrence_date,
                title=updates.get("title"),
                status=updates.get("status"),
                notes=updates.get("notes"),
                cr_number=updates.get("cr_number"),
                skipped=updates.get("skipped") or False,
                override_date=updates.get("override_date"),
                position=updates.get("position"),
            )
        )
    await db.commit()
    await audit.record(
        db,
        actor=user.username,
        action="recurring.override",
        target=f"{key}@{payload.occurrence_date}",
        detail=payload.model_dump(mode="json", exclude_unset=True),
    )
    return {"ok": True}


@router.delete("/{key}/overrides/{occurrence_date}")
async def clear_override(
    key: str,
    occurrence_date: date,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Discard a per-occurrence exception entirely, reverting that one
    occurrence back to whatever the train's own cadence/template would
    normally produce (original date, template-generated title, no notes/CR/
    skip)."""
    rt = await _load(db, key)
    await assert_can_edit_team(db, user, rt.team_id)
    existing = next((o for o in rt.overrides if o.occurrence_date == occurrence_date), None)
    if existing is None:
        return {"ok": True}
    await db.delete(existing)
    await db.commit()
    await audit.record(db, actor=user.username, action="recurring.clear_override", target=f"{key}@{occurrence_date}")
    return {"ok": True}


@router.delete("/{key}", status_code=204)
async def delete_recurring(key: str, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Deleting a release train needs edit rights on the owning team - the
    same rule as creating or editing one. Requiring site-admin here was
    inconsistent: a team editor could already strip a train down to
    nothing via PATCH, but had to ask an admin to remove it."""
    rt = await _load(db, key)
    await assert_can_edit_team(db, user, rt.team_id)
    await db.delete(rt)
    await db.commit()
    await audit.record(db, actor=user.username, action="recurring.delete", target=key)


@router.get("/{key}/occurrences", response_model=list[OccurrenceOut])
async def occurrences(
    key: str,
    start: date | None = None,
    end: date | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    del user
    rt = await _load(db, key)
    range_start = start or (date.today() - timedelta(days=30))
    range_end = end or (date.today() + timedelta(days=180))
    occs = generate_occurrences(rt, range_start, range_end)
    return [OccurrenceOut(**o.__dict__) for o in occs]
