from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.models.recurring import OccurrenceOverride, RecurringTask
from app.models.task import AppEntity, Release, Task
from app.models.user import User
from app.security import assert_can_edit_team, get_current_user
from app.services import audit
from app.services.recurrence_engine import generate_occurrences

router = APIRouter(prefix="/api/calendar", tags=["calendar"])


class CalendarEntry(BaseModel):
    kind: str
    date: date
    team_id: int | None
    app_name: str
    title: str
    environment: str
    owner: str
    notes: str
    cr_number: str
    ref: str
    script_ref: str
    script_params: dict
    position: int | None = None
    rescheduled: bool = False
    is_skipped: bool = False


@router.get("", response_model=list[CalendarEntry])
async def calendar_range(
    start: date | None = None,
    end: date | None = None,
    team_id: int | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    del user
    range_start = start or (date.today() - timedelta(days=45))
    range_end = end or (date.today() + timedelta(days=90))

    entries: list[CalendarEntry] = []

    task_stmt = (
        select(Task)
        .options(selectinload(Task.release).selectinload(Release.app))
        .where(Task.due_date.is_not(None), Task.due_date >= range_start, Task.due_date <= range_end)
    )
    if team_id is not None:
        task_stmt = (
            task_stmt.join(Release, Release.id == Task.release_id)
            .join(AppEntity, AppEntity.id == Release.app_id)
            .where(AppEntity.team_id == team_id)
        )
    task_stmt = task_stmt.order_by(Task.due_date, Task.position, Task.id)
    result = await db.execute(task_stmt)
    for task in result.scalars().all():
        entries.append(
            CalendarEntry(
                kind="oneoff",
                date=task.due_date,
                team_id=task.release.app.team_id,
                app_name=task.release.app.name,
                title=task.title,
                environment=task.environment,
                owner=task.owner,
                notes=task.notes,
                cr_number=task.cr_number,
                ref=str(task.id),
                script_ref=task.script_ref,
                script_params=task.script_params or {},
                position=task.position,
                is_skipped=task.is_skipped,
            )
        )

    recurring_stmt = select(RecurringTask).options(
        selectinload(RecurringTask.rules), selectinload(RecurringTask.overrides)
    )
    if team_id is not None:
        recurring_stmt = recurring_stmt.where(RecurringTask.team_id == team_id)
    result = await db.execute(recurring_stmt)
    for recurring_task in result.scalars().all():
        for occurrence in generate_occurrences(recurring_task, range_start, range_end):
            entries.append(
                CalendarEntry(
                    kind="recurring",
                    date=occurrence.occurrence_date,
                    team_id=occurrence.team_id,
                    app_name=occurrence.app_name,
                    title=occurrence.title,
                    environment=occurrence.environment,
                    owner=occurrence.owner,
                    notes=occurrence.notes,
                    cr_number=occurrence.cr_number,
                    ref=f"{occurrence.recurring_key}@{occurrence.slot_date}",
                    script_ref=occurrence.script_ref,
                    script_params=occurrence.script_params,
                    position=occurrence.position,
                    rescheduled=occurrence.rescheduled,
                    is_skipped=occurrence.skipped,
                )
            )

    return sorted(
        entries,
        key=lambda entry: (
            entry.date,
            # Explicitly positioned entries lead, in their chosen order,
            # regardless of kind - that is what makes a release train
            # orderable against the one-off tasks it shares a day with.
            # Unpositioned entries keep the historical fallback (one-offs
            # before trains, then alphabetical) so a day nobody has ever
            # reordered looks exactly as it did before.
            entry.position if entry.position is not None else 9999,
            0 if entry.kind == "oneoff" else 1,
            entry.title.lower(),
            entry.ref,
        ),
    )


# --------------------------------------------------------------------------
# Day ordering across both kinds of entry
# --------------------------------------------------------------------------


class CalendarReorderRequest(BaseModel):
    """The complete, ordered list of entry refs for one day.

    Refs are the same opaque strings `GET /api/calendar` hands out, so the
    caller never has to know that a one-off is a task id while a release
    train occurrence is `<train key>@<slot date>`.
    """

    date: date
    refs: list[str] = Field(min_length=1, max_length=200)


def _parse_ref(ref: str) -> tuple[str, str]:
    """Split an entry ref into (kind, payload) without trusting its shape.

    A release train key cannot itself contain '@' (see the key validator in
    routers/recurring.py), so the last '@' is an unambiguous separator.
    """
    if "@" in ref:
        return "recurring", ref
    return "oneoff", ref


@router.put("/reorder")
async def reorder_calendar_day(
    payload: CalendarReorderRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Set the display order of everything due on one day, across one-off
    tasks *and* release train occurrences.

    Release trains previously had no way to be positioned at all: their
    calendar entries always reported `position=None` and so always sorted
    after the day's one-off tasks. This is the one endpoint that can order
    the two kinds against each other, because it is the only place that
    writes both `Task.position` and `OccurrenceOverride.position` from a
    single list.

    Scoped to one team on purpose, for the reason spelled out in
    `tasks._list_day_tasks`: `position` orders the cards inside one team's
    day cell, and renumbering across teams lets one person's drag silently
    rewrite another team's calendar.
    """
    refs = payload.refs
    if len(set(refs)) != len(refs):
        raise HTTPException(status_code=400, detail="Reorder payload contains a duplicate entry")

    task_ids: list[int] = []
    occurrence_refs: list[tuple[str, date]] = []
    for ref in refs:
        kind, value = _parse_ref(ref)
        if kind == "oneoff":
            try:
                task_ids.append(int(value))
            except ValueError:
                raise HTTPException(status_code=400, detail=f"'{ref}' is not a valid calendar entry") from None
        else:
            key, _, slot = value.rpartition("@")
            try:
                occurrence_refs.append((key, date.fromisoformat(slot)))
            except ValueError:
                raise HTTPException(status_code=400, detail=f"'{ref}' is not a valid calendar entry") from None

    tasks_by_id: dict[int, Task] = {}
    if task_ids:
        result = await db.execute(
            select(Task).options(selectinload(Task.release).selectinload(Release.app)).where(Task.id.in_(task_ids))
        )
        tasks_by_id = {t.id: t for t in result.scalars().all()}
        missing = [i for i in task_ids if i not in tasks_by_id]
        if missing:
            raise HTTPException(status_code=404, detail=f"Task not found: {missing[0]}")
        off_day = [i for i in task_ids if tasks_by_id[i].due_date != payload.date]
        if off_day:
            raise HTTPException(status_code=400, detail="Reorder payload targets a task from a different day")

    trains_by_key: dict[str, RecurringTask] = {}
    if occurrence_refs:
        keys = {key for key, _ in occurrence_refs}
        result = await db.execute(
            select(RecurringTask)
            .options(selectinload(RecurringTask.rules), selectinload(RecurringTask.overrides))
            .where(RecurringTask.key.in_(keys))
        )
        trains_by_key = {rt.key: rt for rt in result.scalars().all()}
        missing_keys = [k for k in keys if k not in trains_by_key]
        if missing_keys:
            raise HTTPException(status_code=404, detail=f"Release train not found: {missing_keys[0]}")
        for key, slot_date in occurrence_refs:
            # Validate against the occurrence's *effective* date, not its
            # slot date: a rescheduled occurrence keeps its original slot as
            # its identity while displaying on `override_date`, so comparing
            # slot dates would reject exactly the entries the user can see
            # on the day they are reordering.
            existing = next((o for o in trains_by_key[key].overrides if o.occurrence_date == slot_date), None)
            effective = existing.override_date if existing and existing.override_date else slot_date
            if effective != payload.date:
                raise HTTPException(
                    status_code=400, detail="Reorder payload targets an occurrence from a different day"
                )

    # One team, checked before anything is written.
    team_ids = {tasks_by_id[i].release.app.team_id for i in task_ids}
    team_ids |= {trains_by_key[key].team_id for key, _ in occurrence_refs}
    if len(team_ids) > 1:
        raise HTTPException(status_code=400, detail="Reorder payload must target entries from exactly one team")
    for team_id in team_ids:
        await assert_can_edit_team(db, user, team_id)

    for index, ref in enumerate(refs):
        kind, value = _parse_ref(ref)
        if kind == "oneoff":
            tasks_by_id[int(value)].position = index
            continue
        key, _, slot = value.rpartition("@")
        slot_date = date.fromisoformat(slot)
        train = trains_by_key[key]
        override = next((o for o in train.overrides if o.occurrence_date == slot_date), None)
        if override is None:
            # An occurrence only grows an override row once someone acts on
            # it. Creating one here is what makes a train's position
            # durable; every other field stays at its template default.
            override = OccurrenceOverride(recurring_task_id=train.id, occurrence_date=slot_date)
            db.add(override)
            train.overrides.append(override)
        override.position = index

    await db.commit()
    await audit.record(
        db,
        actor=user.username,
        action="calendar.reorder",
        target=str(payload.date),
        detail={"order": refs},
    )
    return {"ok": True, "date": payload.date.isoformat(), "refs": refs}
