from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import features
from app.database import get_db
from app.features import Feature
from app.models.note import Note
from app.models.team import Team, TeamMembership
from app.models.user import User
from app.schemas.note import NoteCreate, NoteOut, NoteReorderEntry, NoteUpdate
from app.security import Role, get_current_user, require_feature, role_of
from app.services import audit

MAX_REORDER_ENTRIES = 1000
"""Upper bound on one drag-reorder request. A section is a handful of
notes; this exists only so a buggy or hostile client cannot push an
unbounded list into a single transaction."""

router = APIRouter(
    prefix="/api/notes",
    tags=["notes"],
    # Optional section: switching it off in Settings must remove the
    # endpoints too, not just hide the page.
    dependencies=[Depends(require_feature(Feature.notes))],
)


async def _editable_team_ids(db: AsyncSession, user: User) -> set[int]:
    """Teams whose shared notes this user may read and write.

    Reuses the existing calendar permission exactly: site admins get every
    team, everyone else gets the teams they hold the 'editor' role on. Team
    *viewers* are excluded on purpose - every user is a viewer of every
    team by default, so including them would put every team's notes in
    front of every user.
    """
    if role_of(user) == Role.admin:
        return set((await db.execute(select(Team.id))).scalars().all())
    result = await db.execute(
        select(TeamMembership.team_id).where(TeamMembership.user_id == user.id, TeamMembership.role == "editor")
    )
    return set(result.scalars().all())


async def _team_names(db: AsyncSession, team_ids: set[int]) -> dict[int, str]:
    if not team_ids:
        return {}
    result = await db.execute(select(Team.id, Team.name).where(Team.id.in_(team_ids)))
    return {row.id: row.name for row in result}


async def _usernames(db: AsyncSession, user_ids: set[int]) -> dict[int, str]:
    if not user_ids:
        return {}
    result = await db.execute(select(User.id, User.username).where(User.id.in_(user_ids)))
    return {row.id: row.username for row in result}


def _to_out(note: Note, user: User, team_names: dict[int, str], usernames: dict[int, str]) -> NoteOut:
    return NoteOut(
        id=note.id,
        title=note.title,
        content=note.content,
        tags=note.tags,
        is_pinned=note.is_pinned,
        position=note.position,
        table_data=note.table_data,
        team_id=note.team_id,
        team_name=team_names.get(note.team_id) if note.team_id else None,
        owner_username=usernames.get(note.user_id) if note.user_id else None,
        is_owner=note.user_id == user.id,
        created_at=note.created_at,
        updated_at=note.updated_at,
    )


async def _decorate(db: AsyncSession, user: User, notes: list[Note]) -> list[NoteOut]:
    """Resolve team names and authors for a batch of notes in two queries
    rather than one lookup per note."""
    team_names = await _team_names(db, {n.team_id for n in notes if n.team_id})
    usernames = await _usernames(db, {n.user_id for n in notes if n.user_id})
    return [_to_out(note, user, team_names, usernames) for note in notes]


async def _get_note_or_404(db: AsyncSession, user: User, note_id: int) -> Note:
    """Fetch a note the user is allowed to read AND write.

    Access is all-or-nothing by design: a personal note belongs to its
    owner alone, and a team note is fully editable by every editor of that
    team. There is deliberately no read-only middle ground - a note you can
    see is a note you can edit, which keeps the UI honest (no disabled
    fields to explain) and matches how the shared calendar already works.
    """
    note = await db.get(Note, note_id)
    if note is None:
        raise HTTPException(status_code=404, detail="Note not found")
    if note.team_id is None:
        if note.user_id != user.id:
            # 404 rather than 403: personal notes are private, so their very
            # existence shouldn't be discoverable by probing ids.
            raise HTTPException(status_code=404, detail="Note not found")
    elif note.team_id not in await _editable_team_ids(db, user):
        raise HTTPException(status_code=404, detail="Note not found")
    return note


async def _assert_can_share_with(db: AsyncSession, user: User, team_id: int) -> None:
    # Sharing requires the sharing feature to be enabled; in local mode
    # there is nobody to share with, so the concept does not exist.
    if not features.is_enabled(Feature.sharing):
        raise HTTPException(status_code=404, detail="Not available in this deployment mode")
    if team_id not in await _editable_team_ids(db, user):
        raise HTTPException(status_code=403, detail="You need edit access to that team to share a note with it")


@router.get("", response_model=list[NoteOut])
async def list_notes(
    q: str = Query("", description="Search title/content/tags"),
    tag: str = Query("", description="Filter by exact tag"),
    scope: str = Query("all", pattern="^(all|personal|team)$"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Personal notes plus the shared notes of every team the user can edit,
    in one call - the sidebar groups them into its two sections client-side,
    so a user on five teams still sees a single "Team" list rather than five."""
    team_ids = await _editable_team_ids(db, user)

    mine = Note.user_id == user.id
    shared = Note.team_id.in_(team_ids) if team_ids else None

    if scope == "personal":
        visible = Note.team_id.is_(None) & mine
    elif scope == "team":
        if shared is None:
            return []
        visible = shared
    elif shared is None:
        visible = Note.team_id.is_(None) & mine
    else:
        visible = (Note.team_id.is_(None) & mine) | shared

    stmt = select(Note).where(visible)
    query = q.strip()
    if query:
        like = f"%{query}%"
        stmt = stmt.where(or_(Note.title.ilike(like), Note.content.ilike(like), Note.tags.ilike(like)))
    stmt = stmt.order_by(Note.is_pinned.desc(), Note.position.asc(), Note.updated_at.desc())
    notes = list((await db.execute(stmt)).scalars().all())

    if tag.strip():
        wanted = tag.strip().lower()
        notes = [n for n in notes if wanted in [t.strip().lower() for t in n.tags.split(",") if t.strip()]]
    return await _decorate(db, user, notes)


@router.post("", response_model=NoteOut, status_code=201)
async def create_note(
    payload: NoteCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if payload.team_id is not None:
        await _assert_can_share_with(db, user, payload.team_id)
    note = Note(
        user_id=user.id,
        team_id=payload.team_id,
        title=payload.title.strip() or "Untitled",
        content=payload.content,
        tags=payload.tags,
        is_pinned=payload.is_pinned,
    )
    db.add(note)
    await db.commit()
    await db.refresh(note)
    await audit.record(db, actor=user.username, action="notes.create", target=note.title)
    return (await _decorate(db, user, [note]))[0]


@router.put("/reorder", response_model=list[NoteOut])
async def reorder_notes(
    payload: list[NoteReorderEntry],
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Persist a drag-reordered section of the notes list in one transaction.

    Declared above `/{note_id}` so the literal path wins over the
    parameterised one - otherwise "reorder" would be parsed as a note id.

    The client sends only the section it actually reordered (personal or
    team, pinned or unpinned) numbered 0..n-1. That is safe because
    `is_pinned` and `team_id` are applied before `position` when listing,
    so identical ranks in two different sections can never interleave.
    """
    if not payload:
        return []
    if len(payload) > MAX_REORDER_ENTRIES:
        raise HTTPException(status_code=400, detail="Too many notes in one reorder request")

    note_ids = [entry.note_id for entry in payload]
    if len(set(note_ids)) != len(note_ids):
        raise HTTPException(status_code=400, detail="The same note appears more than once")

    # Every id is access-checked before anything is written, so a request
    # naming a note the caller can't reach changes nothing at all.
    notes: dict[int, Note] = {}
    for note_id in note_ids:
        notes[note_id] = await _get_note_or_404(db, user, note_id)

    for entry in payload:
        note = notes[entry.note_id]
        if note.position == entry.position:
            continue
        # Written as a Core UPDATE that restates `updated_at` explicitly.
        # `Note.updated_at` carries an `onupdate` hook, so an ordinary
        # write would restamp every dragged note - making the list claim
        # they were just edited, and destroying the recency tiebreak that
        # still orders un-dragged notes. An explicit value in `values()`
        # takes precedence over `onupdate`, so the stamp is preserved.
        await db.execute(
            update(Note)
            .where(Note.id == entry.note_id)
            .values(position=entry.position, updated_at=note.updated_at)
        )

    await db.commit()
    await audit.record(
        db,
        actor=user.username,
        action="note.reorder",
        target=f"{len(payload)} note(s)",
    )

    # The session keeps objects alive past commit (expire_on_commit=False)
    # and the writes above bypassed the ORM, so the identity map still
    # holds the pre-drag positions. Expire just these notes - `expire_all`
    # would also expire `user`, whose next attribute access would then
    # trigger a lazy reload from async context and blow up.
    for note in notes.values():
        db.expire(note)
    result = await db.execute(select(Note).where(Note.id.in_(note_ids)).order_by(Note.position, Note.id))
    return await _decorate(db, user, list(result.scalars().all()))


@router.get("/{note_id}", response_model=NoteOut)
async def get_note(
    note_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    note = await _get_note_or_404(db, user, note_id)
    return (await _decorate(db, user, [note]))[0]


@router.patch("/{note_id}", response_model=NoteOut)
async def update_note(
    note_id: int,
    payload: NoteUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    note = await _get_note_or_404(db, user, note_id)
    changes = payload.model_dump(exclude_unset=True)
    expected = changes.pop("expected_updated_at", None)

    # Optimistic concurrency for shared notes: two people typing in the same
    # team note would otherwise silently overwrite each other, because the
    # editor autosaves whole-document PATCHes. Comparing against the
    # timestamp the client's draft was based on turns that silent data loss
    # into a 409 the UI can offer a choice about. Personal notes can't
    # collide with anyone, so they skip the check entirely.
    if expected is not None and note.team_id is not None:
        stored = note.updated_at
        # SQLite hands back naive datetimes; normalise before comparing so a
        # tz-aware client timestamp doesn't raise instead of comparing.
        if stored.tzinfo is not None and expected.tzinfo is None:
            stored = stored.replace(tzinfo=None)
        elif stored.tzinfo is None and expected.tzinfo is not None:
            expected = expected.replace(tzinfo=None)
        # Round-tripping through JSON can lose sub-millisecond precision, so
        # allow a tiny tolerance rather than flagging a phantom conflict.
        if abs((stored - expected).total_seconds()) > 0.001:
            raise HTTPException(
                status_code=409,
                detail="This note was changed by someone else while you were editing it",
            )

    if "team_id" in changes:
        new_team_id = changes["team_id"]
        if new_team_id != note.team_id:
            # Un-sharing hands the note back to its author's private space,
            # so only the author (or an admin) may do it - otherwise one
            # editor could quietly remove a note from everyone else.
            if new_team_id is None and note.user_id != user.id and role_of(user) != Role.admin:
                raise HTTPException(status_code=403, detail="Only the note's author can move it out of the team")
            if new_team_id is not None:
                await _assert_can_share_with(db, user, new_team_id)

    if "title" in changes:
        changes["title"] = changes["title"].strip() or "Untitled"
    if "table_data" in changes:
        # Re-dump the table WITHOUT exclude_unset so schema defaults
        # (column width, row height, empty cells) are materialized into
        # the stored JSON. `exclude_unset` propagates into nested models,
        # so relying on the dump above would silently persist a column the
        # client sent as `{"id": "c1"}` with no width at all - which then
        # reads back as a missing key rather than the intended default.
        changes["table_data"] = payload.table_data.model_dump() if payload.table_data is not None else None

    for field, value in changes.items():
        setattr(note, field, value)
    await db.commit()
    await db.refresh(note)

    # A note's table can hold thousands of cells - dumping it verbatim into
    # every audit row would balloon the audit log (the fastest-growing
    # table in the app) and drown out the entries that actually matter.
    # Record its shape instead of its contents.
    audit_detail = {k: v for k, v in changes.items() if k != "table_data"}
    if "table_data" in changes:
        table = changes["table_data"]
        audit_detail["table_data"] = {"columns": len(table["columns"]), "rows": len(table["rows"])} if table else None
    await audit.record(db, actor=user.username, action="notes.update", target=note.title, detail=audit_detail)
    return (await _decorate(db, user, [note]))[0]


@router.delete("/{note_id}", status_code=204)
async def delete_note(
    note_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    note = await _get_note_or_404(db, user, note_id)
    # Everyone on the team may edit a shared note, but only its author (or
    # an admin) may destroy it - editing is recoverable, deleting isn't.
    if note.team_id is not None and note.user_id != user.id and role_of(user) != Role.admin:
        raise HTTPException(status_code=403, detail="Only the note's author can delete a team note")
    target = note.title
    await db.delete(note)
    await db.commit()
    await audit.record(db, actor=user.username, action="notes.delete", target=target)
