from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.models.task import AppEntity, Release, Task
from app.models.team import Team
from app.models.user import User
from app.schemas.task import TaskCreate, TaskOut, TaskReorderItem, TaskUpdate
from app.security import assert_can_edit_team, get_current_user
from app.services import audit

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


async def _resolve_local_team(db: AsyncSession) -> Team:
    """Look up the auto-provisioned local workspace team. Called only in
    local mode when the client omitted ``team_id``."""
    from app.seed import LOCAL_TEAM_KEY

    result = await db.execute(select(Team).where(Team.key == LOCAL_TEAM_KEY))
    team = result.scalar_one_or_none()
    if team is None:
        raise HTTPException(
            status_code=500,
            detail="Local workspace not provisioned — ensure_local_workspace must run at startup",
        )
    return team


def _to_out(task: Task) -> TaskOut:
    return TaskOut(
        id=task.id,
        team_id=task.release.app.team_id,
        app_name=task.release.app.name,
        release_name=task.release.name,
        title=task.title,
        due_date=task.due_date,
        position=task.position,
        environment=task.environment,
        status=task.status,
        is_skipped=task.is_skipped,
        owner=task.owner,
        cr_number=task.cr_number,
        notes=task.notes,
        script_ref=task.script_ref,
        script_params=task.script_params or {},
        created_at=task.created_at,
        updated_at=task.updated_at,
    )


def _day_clause(day: date | None):
    return Task.due_date.is_(None) if day is None else Task.due_date == day


async def _get_or_create_release(db: AsyncSession, app_name: str, release_name: str, team_id: int) -> Release:
    # App names are scoped per-team (see AppEntity's uq_apps_name_team
    # constraint) so every team gets its own independent app row even for
    # a shared generic name like "General"/"Adhoc" - otherwise whichever
    # team happened to create that task first would permanently "own" the
    # name and every other team's task creation would 409.
    result = await db.execute(select(AppEntity).where(AppEntity.name == app_name, AppEntity.team_id == team_id))
    app_entity = result.scalar_one_or_none()
    if app_entity is None:
        # Heal a legacy/unassigned app (from before the team model existed)
        # into this team rather than creating a duplicate, but only if no
        # other team has already claimed it.
        result = await db.execute(select(AppEntity).where(AppEntity.name == app_name, AppEntity.team_id.is_(None)))
        app_entity = result.scalar_one_or_none()
        if app_entity is not None:
            app_entity.team_id = team_id
        else:
            app_entity = AppEntity(name=app_name, team_id=team_id)
            db.add(app_entity)
            await db.flush()

    result = await db.execute(select(Release).where(Release.app_id == app_entity.id, Release.name == release_name))
    release = result.scalar_one_or_none()
    if release is None:
        release = Release(app_id=app_entity.id, name=release_name)
        db.add(release)
        try:
            await db.flush()
        except IntegrityError:
            # Two people adding the first task of a new release at the same
            # moment both see "no such release" and both insert. The unique
            # constraint catches the loser; re-reading gives it the row the
            # winner just created, which is exactly what it wanted anyway.
            await db.rollback()
            result = await db.execute(
                select(Release).where(Release.app_id == app_entity.id, Release.name == release_name)
            )
            release = result.scalar_one()
    return release


async def _list_day_tasks(
    db: AsyncSession, due_date: date | None, team_id: int | None, *, exclude_id: int | None = None
) -> list[Task]:
    """Every task on one day *for one team*, in display order.

    Scoping by team is not optional. `position` orders the cards inside a
    single day cell of a single team's calendar - nobody ever sees two
    teams' tasks in one list. Renumbering across all teams meant one
    person dragging a card in their own calendar silently rewrote the
    ordering of every other team's tasks on that date, and two teams
    working on the same release day would fight over positions all day
    long.
    """
    stmt = (
        select(Task)
        .join(Release, Release.id == Task.release_id)
        .join(AppEntity, AppEntity.id == Release.app_id)
        .where(_day_clause(due_date))
        .order_by(Task.position, Task.id)
    )
    stmt = stmt.where(AppEntity.team_id.is_(None) if team_id is None else AppEntity.team_id == team_id)
    result = await db.execute(stmt)
    tasks = list(result.scalars().all())
    if exclude_id is None:
        return tasks
    return [task for task in tasks if task.id != exclude_id]


async def _move_task(
    db: AsyncSession,
    task: Task,
    *,
    target_due_date: date | None,
    requested_position: int | None,
) -> None:
    team_id = task.release.app.team_id
    current_due_date = task.due_date
    siblings = await _list_day_tasks(db, target_due_date, team_id, exclude_id=task.id)
    insert_at = len(siblings) if requested_position is None else max(0, min(requested_position, len(siblings)))
    task.due_date = target_due_date
    siblings.insert(insert_at, task)
    for index, item in enumerate(siblings):
        item.due_date = target_due_date
        item.position = index

    if current_due_date != target_due_date:
        for index, item in enumerate(await _list_day_tasks(db, current_due_date, team_id)):
            item.position = index


async def _load_task_out(db: AsyncSession, task_id: int) -> Task:
    result = await db.execute(
        select(Task).options(selectinload(Task.release).selectinload(Release.app)).where(Task.id == task_id)
    )
    task = result.scalar_one_or_none()
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


# A hard ceiling on any single list response. Well above what a real
# team accumulates in years, but low enough that a malformed client or a
# curious `?limit=99999999` can never try to serialise the entire table
# into one JSON document and take the process down with it.
MAX_PAGE_SIZE = 2000


@router.get("", response_model=list[TaskOut])
async def list_tasks(
    team_id: int | None = None,
    limit: int = Query(default=MAX_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    del user
    stmt = select(Task).options(selectinload(Task.release).selectinload(Release.app))
    if team_id is not None:
        stmt = (
            stmt.join(Release, Release.id == Task.release_id)
            .join(AppEntity, AppEntity.id == Release.app_id)
            .where(AppEntity.team_id == team_id)
        )
    stmt = stmt.order_by(Task.due_date, Task.position, Task.id).limit(limit).offset(offset)
    result = await db.execute(stmt)
    return [_to_out(t) for t in result.scalars().all()]


@router.post("", response_model=TaskOut, status_code=201)
async def create_task(
    payload: TaskCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    from app.features import is_local

    team_id = payload.team_id
    if team_id is None:
        if not is_local():
            raise HTTPException(status_code=422, detail="team_id is required")
        team_id = (await _resolve_local_team(db)).id
    team = await db.get(Team, team_id)
    if team is None:
        raise HTTPException(status_code=404, detail="Team not found")
    await assert_can_edit_team(db, user, team_id)
    release = await _get_or_create_release(db, payload.app_name, payload.release_name, team_id)
    max_position = await db.scalar(
        select(func.max(Task.position))
        .select_from(Task)
        .join(Release, Release.id == Task.release_id)
        .join(AppEntity, AppEntity.id == Release.app_id)
        .where(_day_clause(payload.due_date), AppEntity.team_id == team_id)
    )
    task = Task(
        release_id=release.id,
        title=payload.title,
        due_date=payload.due_date,
        position=(max_position if max_position is not None else -1) + 1,
        environment=payload.environment,
        owner=payload.owner,
        cr_number=payload.cr_number,
        notes=payload.notes,
        script_ref=payload.script_ref,
        script_params=payload.script_params,
    )
    db.add(task)
    await db.commit()
    task = await _load_task_out(db, task.id)
    await audit.record(
        db,
        actor=user.username,
        action="task.create",
        target=f"{payload.app_name}/{payload.release_name}/{payload.title}",
    )
    return _to_out(task)


@router.patch("/{task_id}", response_model=TaskOut)
async def update_task(
    task_id: int,
    payload: TaskUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    task = await _load_task_out(db, task_id)
    await assert_can_edit_team(db, user, task.release.app.team_id)
    changes = payload.model_dump(exclude_unset=True)
    if changes.get("script_params") is None and "script_params" in changes:
        changes["script_params"] = {}
    due_date_change = changes.pop("due_date", task.due_date)
    requested_position = changes.pop("position", None)

    for field, value in changes.items():
        setattr(task, field, value)

    if due_date_change != task.due_date or requested_position is not None:
        await _move_task(db, task, target_due_date=due_date_change, requested_position=requested_position)

    await db.commit()
    task = await _load_task_out(db, task.id)
    await audit.record(
        db,
        actor=user.username,
        action="task.update",
        target=task.title,
        detail=payload.model_dump(mode="json", exclude_unset=True),
    )
    return _to_out(task)


@router.put("/reorder", response_model=list[TaskOut])
async def reorder_tasks(
    payload: list[TaskReorderItem],
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not payload:
        return []

    requested_ids = [item.id for item in payload]
    result = await db.execute(
        select(Task).options(selectinload(Task.release).selectinload(Release.app)).where(Task.id.in_(requested_ids))
    )
    tasks = result.scalars().all()
    by_id = {task.id: task for task in tasks}
    missing_ids = [task_id for task_id in requested_ids if task_id not in by_id]
    if missing_ids:
        raise HTTPException(status_code=404, detail=f"Task not found: {missing_ids[0]}")

    for team_id in {task.release.app.team_id for task in tasks}:
        await assert_can_edit_team(db, user, team_id)

    due_dates = {task.due_date for task in tasks}
    if len(due_dates) != 1:
        raise HTTPException(status_code=400, detail="Task reorder payload must target tasks from exactly one day")

    target_due_date = next(iter(due_dates))
    team_ids = {task.release.app.team_id for task in tasks}
    if len(team_ids) != 1:
        raise HTTPException(
            status_code=400, detail="Task reorder payload must target tasks from exactly one application"
        )
    siblings = await _list_day_tasks(db, target_due_date, next(iter(team_ids)))
    requested_positions = {item.id: item.position for item in payload}
    ordered = sorted(
        siblings,
        key=lambda task: (
            requested_positions.get(task.id, task.position),
            task.position,
            task.id,
        ),
    )
    for index, task in enumerate(ordered):
        task.position = index

    await db.commit()
    await audit.record(
        db,
        actor=user.username,
        action="task.reorder",
        target=str(target_due_date),
        detail={"order": [{"id": task.id, "position": task.position} for task in ordered]},
    )
    # Re-fetch with eager-loaded relationships: _list_day_tasks does not
    # load them (it only updates positions), and accessing task.release.app
    # in _to_out without them raises MissingGreenlet under async SQLAlchemy.
    result = await db.execute(
        select(Task)
        .options(selectinload(Task.release).selectinload(Release.app))
        .where(Task.id.in_([t.id for t in ordered]))
    )
    loaded = {t.id: t for t in result.scalars().all()}
    return [_to_out(loaded[t.id]) for t in ordered]


@router.delete("/{task_id}", status_code=204)
async def delete_task(task_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    result = await db.execute(
        select(Task).options(selectinload(Task.release).selectinload(Release.app)).where(Task.id == task_id)
    )
    task = result.scalar_one_or_none()
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    await assert_can_edit_team(db, user, task.release.app.team_id)
    team_id = task.release.app.team_id
    old_due_date = task.due_date
    await db.delete(task)
    await db.flush()
    # Bug fix: _list_day_tasks requires team_id to scope resequencing to
    # the owning team — omitting it was a TypeError that crashed every
    # task deletion.
    for index, item in enumerate(await _list_day_tasks(db, old_due_date, team_id)):
        item.position = index
    await db.commit()
    await audit.record(db, actor=user.username, action="task.delete", target=str(task_id))
