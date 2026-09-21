from __future__ import annotations

from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.features import Feature
from app.models.todo import TodoFolder, TodoItem
from app.models.user import User
from app.schemas.todo import (
    TodoBreadcrumbSegment,
    TodoFolderCreate,
    TodoFolderOut,
    TodoFolderReorderEntry,
    TodoFolderState,
    TodoFolderUpdate,
    TodoItemCreate,
    TodoItemOut,
    TodoItemReorderEntry,
    TodoItemUpdate,
    TodoMyDayReorderEntry,
    TodoSearchResultOut,
)
from app.security import get_current_user, require_feature
from app.services import audit

# Upper bound on a single drag-and-drop payload: even a very long list is
# a few hundred rows, so anything larger is a bug or an abuse attempt.
MAX_REORDER_ENTRIES = 1000

router = APIRouter(
    prefix="/api/todo",
    tags=["todo"],
    # Optional section: switching it off in Settings must remove the
    # endpoints too, not just hide the page.
    dependencies=[Depends(require_feature(Feature.todo))],
)


def _parent_clause(parent_id: int | None):
    return TodoFolder.parent_id.is_(None) if parent_id is None else TodoFolder.parent_id == parent_id


async def _load_folders(db: AsyncSession, user: User, state: TodoFolderState | None = None) -> list[TodoFolder]:
    stmt = select(TodoFolder).where(TodoFolder.user_id == user.id)
    if state is not None:
        stmt = stmt.where(TodoFolder.state == state)
    stmt = stmt.order_by(TodoFolder.position, TodoFolder.id)
    return list((await db.execute(stmt)).scalars().all())


async def _load_folder_graph(
    db: AsyncSession, user: User
) -> tuple[dict[int, TodoFolder], dict[int | None, list[TodoFolder]]]:
    folders = await _load_folders(db, user)
    folder_map = {folder.id: folder for folder in folders}
    children: dict[int | None, list[TodoFolder]] = defaultdict(list)
    for folder in folders:
        children[folder.parent_id].append(folder)
    for branch in children.values():
        branch.sort(key=lambda folder: (folder.position, folder.id))
    return folder_map, children


async def _folder_direct_counts(db: AsyncSession, user: User) -> tuple[dict[int, int], dict[int, int]]:
    total_stmt = (
        select(TodoItem.folder_id, func.count(TodoItem.id))
        .join(TodoFolder, TodoFolder.id == TodoItem.folder_id)
        .where(TodoFolder.user_id == user.id)
        .group_by(TodoItem.folder_id)
    )
    pending_stmt = (
        select(TodoItem.folder_id, func.count(TodoItem.id))
        .join(TodoFolder, TodoFolder.id == TodoItem.folder_id)
        .where(TodoFolder.user_id == user.id, TodoItem.done.is_(False))
        .group_by(TodoItem.folder_id)
    )
    total_result = await db.execute(total_stmt)
    pending_result = await db.execute(pending_stmt)
    return (
        {folder_id: count for folder_id, count in total_result.all()},
        {folder_id: count for folder_id, count in pending_result.all()},
    )


async def _folder_out_payloads(
    db: AsyncSession, user: User, state: TodoFolderState | None = None
) -> list[TodoFolderOut]:
    folders = await _load_folders(db, user, state=state)
    folder_map = {folder.id: folder for folder in folders}
    children: dict[int | None, list[TodoFolder]] = defaultdict(list)
    for folder in folders:
        children[folder.parent_id].append(folder)
    for branch in children.values():
        branch.sort(key=lambda folder: (folder.position, folder.id))

    direct_total, direct_pending = await _folder_direct_counts(db, user)
    recursive_total: dict[int, int] = {}
    recursive_pending: dict[int, int] = {}

    def visit(folder_id: int) -> tuple[int, int]:
        if folder_id in recursive_total:
            return recursive_total[folder_id], recursive_pending[folder_id]
        total = direct_total.get(folder_id, 0)
        pending = direct_pending.get(folder_id, 0)
        for child in children.get(folder_id, []):
            child_total, child_pending = visit(child.id)
            total += child_total
            pending += child_pending
        recursive_total[folder_id] = total
        recursive_pending[folder_id] = pending
        return total, pending

    for folder in folders:
        visit(folder.id)

    return [
        TodoFolderOut(
            id=folder.id,
            parent_id=folder.parent_id,
            name=folder.name,
            color=folder.color,
            state=folder.state,
            is_system=folder.is_system,
            position=folder.position,
            created_at=folder.created_at,
            item_count=recursive_total.get(folder.id, 0),
            direct_item_count=direct_total.get(folder.id, 0),
            pending_item_count=recursive_pending.get(folder.id, 0),
        )
        for folder in folders
        if folder.id in folder_map
    ]


async def _get_folder_or_404(db: AsyncSession, user: User, folder_id: int) -> TodoFolder:
    folder = await db.get(TodoFolder, folder_id)
    if folder is None or folder.user_id != user.id:
        raise HTTPException(status_code=404, detail="Folder not found")
    return folder


async def _get_item_or_404(db: AsyncSession, user: User, item_id: int) -> TodoItem:
    item = await db.get(TodoItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found")
    folder = await db.get(TodoFolder, item.folder_id)
    if folder is None or folder.user_id != user.id:
        raise HTTPException(status_code=404, detail="Item not found")
    return item


async def _load_items_for_user(db: AsyncSession, user: User, item_ids: list[int]) -> list[TodoItem]:
    """Fetch several items at once, keeping only those in folders this user
    owns - one query instead of two per item."""
    result = await db.execute(
        select(TodoItem)
        .join(TodoFolder, TodoFolder.id == TodoItem.folder_id)
        .where(TodoItem.id.in_(item_ids), TodoFolder.user_id == user.id)
    )
    return list(result.scalars().all())


def _after_max(current_max: int | None) -> int:
    """Next free position after `current_max`, appending at the end.

    Written as an explicit None check rather than `(current_max or -1) + 1`:
    position 0 is a perfectly valid maximum but is falsy, so the `or` form
    handed out 0 again to every row added after the first.
    """
    return 0 if current_max is None else current_max + 1


async def _next_folder_position(db: AsyncSession, user: User, parent_id: int | None) -> int:
    result = await db.execute(
        select(func.max(TodoFolder.position)).where(_parent_clause(parent_id), TodoFolder.user_id == user.id)
    )
    return _after_max(result.scalar_one_or_none())


async def _next_item_position(db: AsyncSession, folder_id: int) -> int:
    result = await db.execute(select(func.max(TodoItem.position)).where(TodoItem.folder_id == folder_id))
    return _after_max(result.scalar_one_or_none())


async def _next_my_day_position(db: AsyncSession, user: User) -> int:
    """Next free slot at the bottom of My Day.

    My Day is a cross-list view ordered by `my_day_position`, so this max is
    taken over every item the user owns rather than one folder. Leaving new
    items on the column default of 0 made them tie with whatever already sat
    at 0 and sort by id, which dropped a freshly added task into the middle
    of a hand-dragged list instead of at the end.
    """
    result = await db.execute(
        select(func.max(TodoItem.my_day_position))
        .join(TodoFolder, TodoItem.folder_id == TodoFolder.id)
        .where(TodoFolder.user_id == user.id)
    )
    return _after_max(result.scalar_one_or_none())


def _folder_breadcrumb(folder_id: int, folder_map: dict[int, TodoFolder]) -> list[TodoBreadcrumbSegment]:
    trail: list[TodoBreadcrumbSegment] = []
    current = folder_map.get(folder_id)
    while current is not None:
        trail.append(TodoBreadcrumbSegment(id=current.id, name=current.name))
        current = folder_map.get(current.parent_id) if current.parent_id is not None else None
    trail.reverse()
    return trail


@router.get("/folders", response_model=list[TodoFolderOut])
async def list_folders(
    state: TodoFolderState | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await _folder_out_payloads(db, user, state=state)


@router.post("/folders", response_model=TodoFolderOut, status_code=201)
async def create_folder(
    payload: TodoFolderCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    # `parent_id` in the payload is accepted and ignored on purpose:
    # to-do folders are a deliberately flat list (nesting was removed - see
    # the flattening migration in database.py and its test), but older
    # clients and saved requests still send the field, and rejecting them
    # would break those callers for no benefit.
    parent_id = None
    folder = TodoFolder(
        parent_id=parent_id,
        user_id=user.id,
        name=payload.name,
        color=payload.color,
        state=payload.state,
        is_system=payload.is_system,
        position=await _next_folder_position(db, user, parent_id),
    )
    db.add(folder)
    await db.commit()
    await db.refresh(folder)
    await audit.record(
        db,
        actor=user.username,
        action="todo.folder_create",
        target=folder.name,
        detail={"parent_id": parent_id, "state": folder.state},
    )
    folder_out = next(entry for entry in await _folder_out_payloads(db, user) if entry.id == folder.id)
    return folder_out


@router.put("/folders/reorder", response_model=list[TodoFolderOut])
async def reorder_folders(
    payload: list[TodoFolderReorderEntry],
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not payload:
        return await _folder_out_payloads(db, user)

    folder_map, _ = await _load_folder_graph(db, user)
    folder_ids = [entry.folder_id for entry in payload]
    missing_ids = [folder_id for folder_id in folder_ids if folder_id not in folder_map]
    if missing_ids:
        raise HTTPException(status_code=404, detail=f"Folder not found: {missing_ids[0]}")

    explicit_parent_ids = {entry.parent_id for entry in payload if entry.parent_id is not None}
    if explicit_parent_ids:
        raise HTTPException(status_code=400, detail="Nested folders are no longer supported")

    for entry in payload:
        folder = folder_map[entry.folder_id]
        folder.parent_id = None
        folder.position = entry.position

    await db.commit()
    names = [folder_map[entry.folder_id].name for entry in payload]
    await audit.record(db, actor=user.username, action="todo.folder_reorder", target=", ".join(names))
    return await _folder_out_payloads(db, user)


@router.patch("/folders/{folder_id}", response_model=TodoFolderOut)
async def update_folder(
    folder_id: int,
    payload: TodoFolderUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    folder = await _get_folder_or_404(db, user, folder_id)
    changes = payload.model_dump(exclude_unset=True)
    actual_changes: dict[str, object] = {}

    if "parent_id" in changes:
        folder.parent_id = None
        actual_changes["parent_id"] = None
        if "position" not in changes:
            folder.position = await _next_folder_position(db, user, None)
            actual_changes["position"] = folder.position

    if "name" in changes and changes["name"] is not None:
        folder.name = changes["name"]
        actual_changes["name"] = folder.name
    if "color" in changes and changes["color"] is not None:
        folder.color = changes["color"]
        actual_changes["color"] = folder.color
    if "position" in changes and changes["position"] is not None:
        folder.position = changes["position"]
        actual_changes["position"] = folder.position

    if "state" in changes and changes["state"] is not None:
        folder.state = changes["state"]
        actual_changes["state"] = changes["state"]

    await db.commit()
    await db.refresh(folder)
    await audit.record(db, actor=user.username, action="todo.folder_update", target=folder.name, detail=actual_changes)
    return next(entry for entry in await _folder_out_payloads(db, user) if entry.id == folder.id)


@router.delete("/folders/{folder_id}", status_code=204)
async def delete_folder(
    folder_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    folder = await _get_folder_or_404(db, user, folder_id)
    target = folder.name
    await db.delete(folder)
    await db.commit()
    await audit.record(db, actor=user.username, action="todo.folder_delete", target=target)


@router.get("/items", response_model=list[TodoItemOut])
async def list_items(
    folder_id: int | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    stmt = select(TodoItem).join(TodoFolder, TodoFolder.id == TodoItem.folder_id).where(TodoFolder.user_id == user.id)
    if folder_id is not None:
        stmt = stmt.where(TodoItem.folder_id == folder_id).order_by(TodoItem.position, TodoItem.id)
    else:
        stmt = stmt.order_by(TodoItem.folder_id, TodoItem.position, TodoItem.id)
    items = (await db.execute(stmt)).scalars().all()
    return [TodoItemOut.model_validate(item) for item in items]


@router.get("/search", response_model=list[TodoSearchResultOut])
async def search_items(
    q: str = Query("", min_length=1),
    limit: int = Query(25, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    query = q.strip()
    if not query:
        return []

    folder_map, _ = await _load_folder_graph(db, user)
    like = f"%{query}%"
    stmt = (
        select(TodoItem)
        .join(TodoFolder, TodoFolder.id == TodoItem.folder_id)
        .where(TodoFolder.user_id == user.id, or_(TodoItem.title.ilike(like), TodoItem.notes.ilike(like)))
        .order_by(TodoItem.is_favorite.desc(), TodoItem.done.asc(), TodoItem.updated_at.desc())
        .limit(limit)
    )
    items = (await db.execute(stmt)).scalars().all()
    return [
        TodoSearchResultOut(
            id=item.id,
            folder_id=item.folder_id,
            title=item.title,
            notes=item.notes,
            deadline=item.deadline,
            done=item.done,
            is_favorite=item.is_favorite,
            updated_at=item.updated_at,
            folder_path=_folder_breadcrumb(item.folder_id, folder_map),
        )
        for item in items
    ]


@router.post("/items", response_model=TodoItemOut, status_code=201)
async def create_item(
    payload: TodoItemCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    await _get_folder_or_404(db, user, payload.folder_id)
    item = TodoItem(
        folder_id=payload.folder_id,
        title=payload.title,
        notes=payload.notes,
        deadline=payload.deadline,
        done=payload.done,
        is_favorite=payload.is_favorite,
        position=await _next_item_position(db, payload.folder_id),
        my_day_position=await _next_my_day_position(db, user),
    )
    db.add(item)
    await db.commit()
    await db.refresh(item)
    await audit.record(db, actor=user.username, action="todo.item_create", target=item.title)
    return TodoItemOut.model_validate(item)


@router.put("/items/reorder", response_model=list[TodoItemOut])
async def reorder_items(
    payload: list[TodoItemReorderEntry],
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Apply a whole drag-and-drop in one transaction.

    Dragging a task used to issue one PATCH per affected row, in sequence:
    slow on a long list, and if any call failed part-way the board was left
    half-reordered with no way back. Here every row moves or none does, and
    the caller gets the authoritative new ordering back in the response.
    """
    if not payload:
        return []
    if len(payload) > MAX_REORDER_ENTRIES:
        raise HTTPException(status_code=400, detail="Too many items in one reorder request")

    item_ids = [entry.item_id for entry in payload]
    if len(set(item_ids)) != len(item_ids):
        raise HTTPException(status_code=400, detail="The same item appears more than once")

    # Ownership is checked for every item and every destination folder up
    # front, so a request that touches anything the caller doesn't own
    # changes nothing at all.
    items = {item.id: item for item in await _load_items_for_user(db, user, item_ids)}
    missing = [item_id for item_id in item_ids if item_id not in items]
    if missing:
        raise HTTPException(status_code=404, detail=f"Task not found: {missing[0]}")

    for folder_id in {entry.folder_id for entry in payload}:
        await _get_folder_or_404(db, user, folder_id)

    for entry in payload:
        item = items[entry.item_id]
        item.folder_id = entry.folder_id
        item.position = entry.position

    await db.commit()
    await audit.record(
        db,
        actor=user.username,
        action="todo.item_reorder",
        target=f"{len(payload)} task(s)",
    )

    result = await db.execute(
        select(TodoItem).where(TodoItem.id.in_(item_ids)).order_by(TodoItem.folder_id, TodoItem.position)
    )
    return [TodoItemOut.model_validate(item) for item in result.scalars().all()]


@router.put("/items/my-day/reorder", response_model=list[TodoItemOut])
async def reorder_my_day_items(
    payload: list[TodoMyDayReorderEntry],
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Re-rank the cross-list My Day view in one transaction.

    Separate from `/items/reorder` because this writes `my_day_position`
    and never touches `folder_id` or `position` - prioritising your day
    must not reshuffle the lists those tasks came from.

    Declared above `/items/{item_id}` so the literal path wins over the
    parameterised one.
    """
    if not payload:
        return []
    if len(payload) > MAX_REORDER_ENTRIES:
        raise HTTPException(status_code=400, detail="Too many items in one reorder request")

    item_ids = [entry.item_id for entry in payload]
    if len(set(item_ids)) != len(item_ids):
        raise HTTPException(status_code=400, detail="The same item appears more than once")

    # Ownership is verified for every id before anything is written, so a
    # request touching a task the caller doesn't own changes nothing.
    items = {item.id: item for item in await _load_items_for_user(db, user, item_ids)}
    missing = [item_id for item_id in item_ids if item_id not in items]
    if missing:
        raise HTTPException(status_code=404, detail=f"Task not found: {missing[0]}")

    for entry in payload:
        items[entry.item_id].my_day_position = entry.my_day_position

    await db.commit()
    await audit.record(
        db,
        actor=user.username,
        action="todo.my_day_reorder",
        target=f"{len(payload)} task(s)",
    )

    result = await db.execute(
        select(TodoItem).where(TodoItem.id.in_(item_ids)).order_by(TodoItem.my_day_position, TodoItem.id)
    )
    return [TodoItemOut.model_validate(item) for item in result.scalars().all()]


@router.patch("/items/{item_id}", response_model=TodoItemOut)
async def update_item(
    item_id: int,
    payload: TodoItemUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    item = await _get_item_or_404(db, user, item_id)
    changes = payload.model_dump(exclude_unset=True)

    next_folder_id = changes.get("folder_id", item.folder_id)
    if next_folder_id != item.folder_id:
        await _get_folder_or_404(db, user, next_folder_id)
        if "position" not in changes:
            changes["position"] = await _next_item_position(db, next_folder_id)

    for field, value in changes.items():
        setattr(item, field, value)

    await db.commit()
    await db.refresh(item)
    await audit.record(db, actor=user.username, action="todo.item_update", target=item.title, detail=changes)
    return TodoItemOut.model_validate(item)


@router.delete("/items/{item_id}", status_code=204)
async def delete_item(
    item_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    item = await _get_item_or_404(db, user, item_id)
    target = item.title
    await db.delete(item)
    await db.commit()
    await audit.record(db, actor=user.username, action="todo.item_delete", target=target)
