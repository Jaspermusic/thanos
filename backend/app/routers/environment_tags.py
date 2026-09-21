from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.environment_tag import EnvironmentTag
from app.models.recurring import RecurringTask
from app.models.task import Task
from app.models.user import User
from app.schemas.environment_tag import (
    EnvironmentTagCreate,
    EnvironmentTagOut,
    EnvironmentTagReorderItem,
    EnvironmentTagUpdate,
)
from app.security import Role, get_current_user, require_role
from app.services import audit

router = APIRouter(prefix="/api/environment-tags", tags=["environment-tags"])


async def _list_tags(db: AsyncSession) -> list[EnvironmentTag]:
    result = await db.execute(select(EnvironmentTag).order_by(EnvironmentTag.position, EnvironmentTag.id))
    return result.scalars().all()


async def _get_tag(db: AsyncSession, tag_id: int) -> EnvironmentTag:
    result = await db.execute(select(EnvironmentTag).where(EnvironmentTag.id == tag_id))
    tag = result.scalar_one_or_none()
    if tag is None:
        raise HTTPException(status_code=404, detail="Environment tag not found")
    return tag


async def _ensure_name_available(db: AsyncSession, name: str, *, exclude_id: int | None = None) -> None:
    stmt = select(EnvironmentTag.id).where(func.lower(EnvironmentTag.name) == name.lower())
    if exclude_id is not None:
        stmt = stmt.where(EnvironmentTag.id != exclude_id)
    existing_id = await db.scalar(stmt.limit(1))
    if existing_id is not None:
        raise HTTPException(status_code=400, detail="An environment tag with that name already exists")


async def _resequence_tags(db: AsyncSession) -> list[EnvironmentTag]:
    tags = await _list_tags(db)
    for index, tag in enumerate(tags):
        tag.position = index
    return tags


@router.get("", response_model=list[EnvironmentTagOut])
async def list_environment_tags(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    del user
    return await _list_tags(db)


# Mutations are admin-only, not operator.
#
# Environment tags are a single global taxonomy shared by every team, and a
# rename rewrites the `environment` column on Tasks and RecurringTasks
# across all of them. `require_role(Role.operator)` means "an editor on at
# least one team", so it would let one team's operator silently rewrite
# another team's data. Reading stays open to any authenticated user - the
# tags are needed to render essentially every page.


@router.post("", response_model=EnvironmentTagOut, status_code=201)
async def create_environment_tag(
    payload: EnvironmentTagCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role(Role.admin)),
):
    await _ensure_name_available(db, payload.name)
    siblings = await _list_tags(db)
    insert_at = len(siblings) if payload.position is None else max(0, min(payload.position, len(siblings)))
    tag = EnvironmentTag(name=payload.name, color=payload.color)
    siblings.insert(insert_at, tag)
    for index, item in enumerate(siblings):
        item.position = index
        db.add(item)
    await db.commit()
    await db.refresh(tag)
    await audit.record(
        db,
        actor=user.username,
        action="environment_tag.create",
        target=tag.name,
        detail={"color": tag.color, "position": tag.position},
    )
    return tag


@router.patch("/{tag_id}", response_model=EnvironmentTagOut)
async def update_environment_tag(
    tag_id: int,
    payload: EnvironmentTagUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role(Role.admin)),
):
    tag = await _get_tag(db, tag_id)
    changes = payload.model_dump(exclude_unset=True)
    old_name = tag.name
    new_name = changes.get("name", tag.name)

    if "name" in changes:
        await _ensure_name_available(db, new_name, exclude_id=tag.id)

    if "name" in changes and new_name != old_name:
        task_result = await db.execute(select(Task).where(Task.environment == old_name))
        for task in task_result.scalars().all():
            task.environment = new_name
        recurring_result = await db.execute(select(RecurringTask).where(RecurringTask.environment == old_name))
        for recurring in recurring_result.scalars().all():
            recurring.environment = new_name
        tag.name = new_name

    if "color" in changes:
        tag.color = changes["color"]

    if "position" in changes:
        tags = [item for item in await _list_tags(db) if item.id != tag.id]
        insert_at = max(0, min(changes["position"], len(tags)))
        tags.insert(insert_at, tag)
        for index, item in enumerate(tags):
            item.position = index

    await db.commit()
    await db.refresh(tag)
    await audit.record(
        db,
        actor=user.username,
        action="environment_tag.update",
        target=tag.name,
        detail=changes,
    )
    return tag


@router.put("/reorder", response_model=list[EnvironmentTagOut])
async def reorder_environment_tags(
    payload: list[EnvironmentTagReorderItem],
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role(Role.admin)),
):
    if not payload:
        return await _list_tags(db)

    tags = await _list_tags(db)
    by_id = {tag.id: tag for tag in tags}
    requested_ids = {item.id for item in payload}
    missing_ids = [tag_id for tag_id in requested_ids if tag_id not in by_id]
    if missing_ids:
        raise HTTPException(status_code=404, detail=f"Environment tag not found: {missing_ids[0]}")

    requested_positions = {item.id: item.position for item in payload}
    ordered = sorted(
        tags,
        key=lambda tag: (
            requested_positions.get(tag.id, tag.position),
            tag.position,
            tag.id,
        ),
    )
    for index, tag in enumerate(ordered):
        tag.position = index

    await db.commit()
    await audit.record(
        db,
        actor=user.username,
        action="environment_tag.reorder",
        target="environment_tags",
        detail={"order": [{"id": tag.id, "position": tag.position} for tag in ordered]},
    )
    return ordered


@router.delete("/{tag_id}", status_code=204)
async def delete_environment_tag(
    tag_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role(Role.admin)),
):
    tag = await _get_tag(db, tag_id)
    task_count = await db.scalar(select(func.count(Task.id)).where(Task.environment == tag.name))
    recurring_count = await db.scalar(select(func.count(RecurringTask.id)).where(RecurringTask.environment == tag.name))
    if task_count or recurring_count:
        raise HTTPException(
            status_code=400,
            detail=(
                f'Cannot delete environment tag "{tag.name}" because it is still used by '
                f"{task_count or 0} task(s) and {recurring_count or 0} release train(s)"
            ),
        )

    target = tag.name
    await db.delete(tag)
    await db.flush()
    await _resequence_tags(db)
    await db.commit()
    await audit.record(db, actor=user.username, action="environment_tag.delete", target=target)
