"""Per-user off-site sync: carry one person's data between deployments.

**The problem this solves.** `services/cloud_backup.py` ships the *whole*
database to a bucket, which is exactly right for disaster recovery and
exactly wrong for the thing people actually ask for: "I've been running
Thanos on my laptop, the team now has a server - how do I get my stuff
onto it?" A full-database archive can't answer that, because restoring it
would flatten everyone else's data. And on a shared server all of a team's
data sits in one folder, so there is no way to hand one person their own
slice.

So this module works at a different granularity: one user, one archive.

    ./run.sh start --local     # work on a laptop
    -> Settings -> My data -> Push to bucket
    ... later, on the shared server ...
    -> Settings -> My data -> Pull from bucket

**Where it goes.** Either a bucket the user pasted in themselves, or - if
they left it blank - a folder named after them underneath the deployment's
admin bucket. `effective_destination` is the single place that decision is
made, and the per-user folder is *derived from the username*, never
supplied by the caller, so one account can't aim its sync at another's
folder. See `models/user_sync.py`.

**What's in an archive.** Gzipped JSON, not a tarball, because unlike a
full backup this is data an operator may well want to read:

    notes, todo folders/items    - always; these belong to one person
    teams they can edit, and     - so a release engineer's calendar comes
    those teams' apps,             with them, which is the whole point of
    releases, tasks and            "basically everything I own"
    release trains

**Import is a merge and only ever a merge.** Nothing is updated in place
and nothing is ever deleted. An item that already exists at the
destination - matched on a natural key, because the two databases allocate
row ids independently - is skipped and counted. That rule is what makes
pulling safe to do on a server that already has data in it, and safe to do
twice: the second pull is a no-op.

**Team data only lands where the user already has rights.** A pulled
archive can name a team that doesn't exist here, or one the user may only
read. Rather than silently inventing teams (or silently dropping data),
those teams are skipped and named in the result, so the user can see
exactly what didn't come across and ask an admin for access.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.note import Note
from app.models.recurring import OccurrenceOverride, RecurrenceRule, RecurringTask
from app.models.task import AppEntity, Release, Task
from app.models.team import Team, TeamMembership
from app.models.todo import TodoFolder, TodoItem
from app.models.user import User
from app.models.user_sync import UserSyncState
from app.security import Role, role_of
from app.services import cloud_backup
from app.services.cloud_backup import CloudBackupError, RemoteObject

log = structlog.get_logger()

ARCHIVE_PREFIX = "thanos-user-"
ARCHIVE_SUFFIX = ".json.gz"
LATEST_NAME = f"{ARCHIVE_PREFIX}latest{ARCHIVE_SUFFIX}"
ARCHIVE_FORMAT = 1

#: Same shape rule as the full-backup archives: a name reaching download or
#: delete has to look exactly like something this module wrote, so no path
#: separators, no "..", and no wildcard that gcloud would expand into
#: "every object under this prefix". 160 (not 80) so a max-length username
#: (64 chars) plus its user-id prefix and the microsecond-precision
#: timestamp can never overflow this and make a name this module just
#: generated fail its own validator.
OBJECT_NAME_RE = re.compile(rf"^{re.escape(ARCHIVE_PREFIX)}[A-Za-z0-9._-]{{1,160}}{re.escape(ARCHIVE_SUFFIX)}$")

#: Folder under the admin bucket that per-user archives live in, keeping
#: them clearly separate from the deployment-wide `thanos-data-*` ones.
FALLBACK_FOLDER = "users"

MAX_KEEP = 20
#: Refuse to load an archive larger than this. A pull parses the whole
#: document into memory, so an oversized (or wrong) object must be rejected
#: before it is read, not after.
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024

#: One lock per user, serialising that user's push/pull/delete against
#: each other.
#:
#: Every one of those is a multi-step sequence of gcloud calls with awaits
#: in between, so two overlapping runs (an impatient double-click, or the
#: scheduler ticking while a manual push is in flight) interleave. The
#: damaging order is: push A uploads, push B uploads, push B copies its
#: archive to `latest`, push A copies *its older* archive over `latest` -
#: leaving the pointer that "restore my data" reaches for aimed at stale
#: data, silently. Pruning concurrently with an upload has the same shape.
#:
#: Keyed by user id, so users never block each other. The dict only grows
#: to the number of users that have ever synced, which is bounded and
#: small; not worth the complexity of eviction.
_user_locks: dict[int, asyncio.Lock] = {}


def _lock_for(user_id: int) -> asyncio.Lock:
    lock = _user_locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _user_locks[user_id] = lock
    return lock


class UserSyncError(Exception):
    """An expected, reportable failure, phrased for the person reading it
    in Settings rather than for a stack trace."""


@dataclass
class Destination:
    uri: str
    #: "personal" if the user supplied their own bucket, "shared" if this
    #: is the per-user folder under the deployment's admin bucket.
    source: str


@dataclass
class ImportCounts:
    """What a pull actually did. Every number is a count of rows *created*;
    a merge never updates or deletes, so there is nothing else to report."""

    notes: int = 0
    todo_folders: int = 0
    todo_items: int = 0
    apps: int = 0
    releases: int = 0
    tasks: int = 0
    release_trains: int = 0
    recurrence_rules: int = 0
    occurrence_overrides: int = 0
    skipped_teams: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "notes": self.notes,
            "todo_folders": self.todo_folders,
            "todo_items": self.todo_items,
            "apps": self.apps,
            "releases": self.releases,
            "tasks": self.tasks,
            "release_trains": self.release_trains,
            "recurrence_rules": self.recurrence_rules,
            "occurrence_overrides": self.occurrence_overrides,
            "skipped_teams": self.skipped_teams,
        }


# --------------------------------------------------------------------------
# Destination resolution
# --------------------------------------------------------------------------


def user_folder(user_id: int, username: str) -> str:
    """A bucket-safe folder name derived from a user.

    Derived, never supplied: this is what stops one account from pointing
    its sync at another's folder. The numeric id is the actual uniqueness
    guarantee (usernames may contain '@'/'+'/'.' side by side, and the old
    slug-only scheme collapsed all of those to the same '-', so e.g.
    "alice+ops" and "alice@ops" - two distinct, DB-unique accounts - used
    to land in the identical folder and could read/overwrite each other's
    archive). The slug is kept only as a human-readable suffix.
    """
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", (username or "").strip().lower()).strip("-._")
    return f"{user_id}-{slug}" if slug else str(user_id)


async def get_state(db: AsyncSession, user: User) -> UserSyncState:
    """Fetch (or lazily create) this user's sync row."""
    state = (await db.execute(select(UserSyncState).where(UserSyncState.user_id == user.id))).scalar_one_or_none()
    if state is not None:
        return state
    state = UserSyncState(user_id=user.id)
    db.add(state)
    await db.commit()
    await db.refresh(state)
    return state


async def effective_destination(db: AsyncSession, user: User) -> Destination:
    """Where this user's archives are read from and written to.

    Raises rather than guessing when neither a personal nor an admin bucket
    is configured - "silently did nothing" is the worst possible outcome
    for a backup feature.
    """
    state = await get_state(db, user)
    personal = (state.bucket_uri or "").strip()
    if personal:
        return Destination(uri=cloud_backup.normalize_uri(personal), source="personal")

    admin_state = await cloud_backup.get_state(db)
    shared = (admin_state.bucket_uri or "").strip()
    if not shared:
        raise UserSyncError(
            "No bucket to sync to. Either set your own bucket below, or ask an admin to configure the "
            "deployment's bucket under Admin - Off-site backup."
        )
    base = cloud_backup.normalize_uri(shared)
    # Assigned once, on first use, and never recomputed - so a later
    # username change can't shift this user onto a different folder and
    # strand their existing archives under the old one.
    if not state.shared_folder:
        state.shared_folder = user_folder(user.id, user.username)
        await db.commit()
        await db.refresh(state)
    return Destination(uri=f"{base}/{FALLBACK_FOLDER}/{state.shared_folder}", source="shared")


# --------------------------------------------------------------------------
# Export
# --------------------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _day(value: date | None) -> str | None:
    return value.isoformat() if value else None


async def editable_team_ids(db: AsyncSession, user: User) -> list[int]:
    """Teams whose calendar data belongs in this user's archive.

    An admin owns everything by the same rule that lets them edit
    everything; anyone else gets the teams they hold 'editor' on. Viewers
    are excluded on purpose - a read-only member carrying a team's release
    calendar into another deployment is data exfiltration, not a backup.
    """
    if role_of(user) == Role.admin:
        return list((await db.execute(select(Team.id).order_by(Team.id))).scalars().all())
    result = await db.execute(
        select(TeamMembership.team_id).where(TeamMembership.user_id == user.id, TeamMembership.role == "editor")
    )
    return sorted(result.scalars().all())


async def build_archive(db: AsyncSession, user: User) -> dict:
    """The full JSON document for one user. Ids are included for internal
    cross-referencing within the document only - the importer never trusts
    them, because the destination allocates its own."""
    team_ids = await editable_team_ids(db, user)

    # Own personal notes, plus the shared notes of teams the user can edit -
    # a team note someone else authored is still part of "my working set",
    # and leaving it behind would mean pulling on a fresh server produced a
    # half-empty Notes page.
    note_filter = Note.user_id == user.id
    if team_ids:
        note_filter = note_filter | Note.team_id.in_(team_ids)
    notes = (await db.execute(select(Note).where(note_filter))).scalars().all()

    folders = (await db.execute(select(TodoFolder).where(TodoFolder.user_id == user.id))).scalars().all()
    folder_ids = [f.id for f in folders]
    items = (
        (await db.execute(select(TodoItem).where(TodoItem.folder_id.in_(folder_ids)))).scalars().all()
        if folder_ids
        else []
    )

    teams = (
        (await db.execute(select(Team).where(Team.id.in_(team_ids)).order_by(Team.key))).scalars().all()
        if team_ids
        else []
    )
    apps = (
        (await db.execute(select(AppEntity).where(AppEntity.team_id.in_(team_ids)))).scalars().all() if team_ids else []
    )
    app_ids = [a.id for a in apps]
    releases = (await db.execute(select(Release).where(Release.app_id.in_(app_ids)))).scalars().all() if app_ids else []
    release_ids = [r.id for r in releases]
    tasks = (
        (await db.execute(select(Task).where(Task.release_id.in_(release_ids)))).scalars().all() if release_ids else []
    )
    trains = (
        (await db.execute(select(RecurringTask).where(RecurringTask.team_id.in_(team_ids)))).scalars().all()
        if team_ids
        else []
    )
    train_ids = [t.id for t in trains]
    rules = (
        (await db.execute(select(RecurrenceRule).where(RecurrenceRule.recurring_task_id.in_(train_ids))))
        .scalars()
        .all()
        if train_ids
        else []
    )
    overrides = (
        (await db.execute(select(OccurrenceOverride).where(OccurrenceOverride.recurring_task_id.in_(train_ids))))
        .scalars()
        .all()
        if train_ids
        else []
    )

    team_key_by_id = {t.id: t.key for t in teams}

    return {
        "format": ARCHIVE_FORMAT,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "username": user.username,
        "notes": [
            {
                "title": n.title,
                "content": n.content,
                # Stored as a comma-separated string, not a list - see
                # models/note.py.
                "tags": n.tags,
                "is_pinned": n.is_pinned,
                # Manual drag order; without this a restore silently
                # reshuffles the notes list back to recency order.
                "position": n.position,
                # The attached spreadsheet table. Omitting this would lose
                # the table silently while the note itself came across
                # looking fine, which is the worst kind of data loss.
                "table_data": n.table_data,
                "team_key": team_key_by_id.get(n.team_id) if n.team_id else None,
                "created_at": _iso(n.created_at),
                "updated_at": _iso(n.updated_at),
            }
            for n in notes
        ],
        "todo_folders": [
            {
                "id": f.id,
                "parent_id": f.parent_id,
                "name": f.name,
                "color": f.color,
                "state": f.state,
                # Without this a restore turns the hidden Tasks-tab inbox
                # into an ordinary visible list.
                "is_system": f.is_system,
                "position": f.position,
            }
            for f in folders
        ],
        "todo_items": [
            {
                "folder_id": i.folder_id,
                "title": i.title,
                "notes": i.notes,
                "deadline": _day(i.deadline),
                "done": i.done,
                "is_favorite": i.is_favorite,
                "position": i.position,
                "my_day_position": i.my_day_position,
            }
            for i in items
        ],
        "teams": [{"key": t.key, "name": t.name, "description": t.description, "color": t.color} for t in teams],
        "apps": [
            {"id": a.id, "team_key": team_key_by_id.get(a.team_id), "name": a.name, "description": a.description}
            for a in apps
        ],
        "releases": [{"id": r.id, "app_id": r.app_id, "name": r.name} for r in releases],
        "tasks": [
            {
                "release_id": t.release_id,
                "title": t.title,
                "due_date": _day(t.due_date),
                "position": t.position,
                "environment": t.environment,
                "status": t.status,
                "is_skipped": t.is_skipped,
                "owner": t.owner,
                "cr_number": t.cr_number,
                "notes": t.notes,
                "script_ref": t.script_ref,
                "script_params": t.script_params,
            }
            for t in tasks
        ],
        "release_trains": [
            {
                "id": rt.id,
                "key": rt.key,
                "team_key": team_key_by_id.get(rt.team_id),
                "app_name": rt.app_name,
                "title_template": rt.title_template,
                "start_number": rt.start_number,
                "environment": rt.environment,
                "owner": rt.owner,
                "script_ref": rt.script_ref,
                "script_params": rt.script_params,
                "end_date": _day(rt.end_date),
            }
            for rt in trains
        ],
        "recurrence_rules": [
            {
                "recurring_task_id": r.recurring_task_id,
                "effective_from": _day(r.effective_from),
                "interval_weeks": r.interval_weeks,
                "start_number": r.start_number,
            }
            for r in rules
        ],
        "occurrence_overrides": [
            {
                "recurring_task_id": o.recurring_task_id,
                "occurrence_date": _day(o.occurrence_date),
                "title": o.title,
                "status": o.status,
                "notes": o.notes,
                "cr_number": o.cr_number,
                "skipped": o.skipped,
                "position": o.position,
                "override_date": _day(o.override_date),
            }
            for o in overrides
        ],
    }


# --------------------------------------------------------------------------
# Import (merge)
# --------------------------------------------------------------------------


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _parse_day(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


async def _merge_notes(db: AsyncSession, user: User, payload: dict, counts: ImportCounts) -> None:
    """Notes are matched on (team, title, created_at). Row ids can't be used
    - the two databases allocate them independently - and title alone would
    treat two legitimately different notes called "Runbook" as the same one.

    A note that was shared with a team lands back on that team if it exists
    here and the user may edit it; otherwise it becomes a personal note.
    Keeping it as a team note would be worse than useless - it would point
    at a team id this database may have given to somebody else entirely.
    """
    allowed_ids = set(await editable_team_ids(db, user))
    teams = (await db.execute(select(Team))).scalars().all()
    team_id_by_key = {t.key: t.id for t in teams if t.id in allowed_ids}

    # Scoped exactly like the export, so a team note a colleague authored is
    # recognised as already present instead of being duplicated on pull.
    note_filter = Note.user_id == user.id
    if allowed_ids:
        note_filter = note_filter | Note.team_id.in_(allowed_ids)
    existing = (await db.execute(select(Note).where(note_filter))).scalars().all()

    seen = {(n.team_id, n.title, _iso(n.created_at)) for n in existing}
    for row in payload.get("notes") or []:
        team_id = team_id_by_key.get(row.get("team_key")) if row.get("team_key") else None
        key = (team_id, row.get("title") or "", row.get("created_at"))
        if key in seen:
            continue
        seen.add(key)
        table_data = row.get("table_data")
        db.add(
            Note(
                user_id=user.id,
                team_id=team_id,
                title=row.get("title") or "Untitled",
                content=row.get("content") or "",
                tags=row.get("tags") or "",
                is_pinned=bool(row.get("is_pinned")),
                # Older exports predate manual ordering.
                position=row.get("position") or 0,
                table_data=table_data if isinstance(table_data, dict) else None,
                created_at=_parse_dt(row.get("created_at")) or datetime.now(timezone.utc),
                updated_at=_parse_dt(row.get("updated_at")) or datetime.now(timezone.utc),
            )
        )
        counts.notes += 1


async def _merge_todos(db: AsyncSession, user: User, payload: dict, counts: ImportCounts) -> None:
    """Folders are matched on their full path from the root, so "Work/Notes"
    and "Personal/Notes" stay distinct. Items are matched on
    (folder, title)."""
    folders = (await db.execute(select(TodoFolder).where(TodoFolder.user_id == user.id))).scalars().all()
    local_by_id = {f.id: f for f in folders}

    def local_path(folder: TodoFolder) -> tuple[str, ...]:
        parts: list[str] = []
        cursor: TodoFolder | None = folder
        guard = 0
        while cursor is not None and guard < 64:
            parts.append(cursor.name)
            cursor = local_by_id.get(cursor.parent_id) if cursor.parent_id else None
            guard += 1
        return tuple(reversed(parts))

    # Keyed on (is_system, path) rather than path alone. The hidden
    # Tasks-tab inbox is allowed to share a name with a list the user
    # created, and merging the two on restore would drag the inbox's
    # tasks into a visible list (or hide the visible one).
    path_to_local: dict[tuple[bool, tuple[str, ...]], TodoFolder] = {
        (bool(f.is_system), local_path(f)): f for f in folders
    }

    source_by_id = {row["id"]: row for row in (payload.get("todo_folders") or []) if row.get("id") is not None}
    id_map: dict[int, int] = {}
    resolving: set[int] = set()

    async def ensure(source_id: int) -> TodoFolder | None:
        """Create (or find) the destination folder matching a source folder,
        creating its ancestors first. The `resolving` guard makes a cyclic
        parent chain in a hand-edited archive terminate instead of
        recursing until the stack blows."""
        row = source_by_id.get(source_id)
        if row is None or source_id in resolving:
            return None
        mapped = id_map.get(source_id)
        if mapped is not None:
            return local_by_id.get(mapped)

        resolving.add(source_id)
        try:
            parent_source = row.get("parent_id")
            parent = await ensure(parent_source) if parent_source else None
            path = (*(local_path(parent) if parent else ()), row.get("name") or "Untitled")
            is_system = bool(row.get("is_system"))
            found = path_to_local.get((is_system, path))
            if found is None:
                found = TodoFolder(
                    user_id=user.id,
                    parent_id=parent.id if parent else None,
                    name=row.get("name") or "Untitled",
                    color=row.get("color") or "",
                    state=row.get("state") or "active",
                    # Older exports predate the system-folder flag.
                    is_system=is_system,
                    position=row.get("position") or 0,
                )
                db.add(found)
                # Needed now, not at final commit: the id becomes the
                # parent_id of the folders created beneath it.
                await db.flush()
                counts.todo_folders += 1
                path_to_local[(is_system, path)] = found
                local_by_id[found.id] = found
            id_map[source_id] = found.id
            return found
        finally:
            resolving.discard(source_id)

    for source_id in list(source_by_id):
        await ensure(source_id)

    item_rows = payload.get("todo_items") or []
    folder_ids = [f.id for f in local_by_id.values()]
    existing_items = (
        (await db.execute(select(TodoItem).where(TodoItem.folder_id.in_(folder_ids)))).scalars().all()
        if folder_ids
        else []
    )
    seen = {(i.folder_id, i.title) for i in existing_items}
    for row in item_rows:
        target_id = id_map.get(row.get("folder_id"))
        if target_id is None:
            continue
        key = (target_id, row.get("title") or "")
        if key in seen:
            continue
        seen.add(key)
        db.add(
            TodoItem(
                folder_id=target_id,
                title=row.get("title") or "Untitled",
                notes=row.get("notes") or "",
                deadline=_parse_day(row.get("deadline")),
                done=bool(row.get("done")),
                is_favorite=bool(row.get("is_favorite")),
                position=row.get("position") or 0,
                # Absent in exports written before My Day ordering existed;
                # 0 puts them in the deadline/id fallback order.
                my_day_position=row.get("my_day_position") or 0,
            )
        )
        counts.todo_items += 1


async def _merge_team_data(db: AsyncSession, user: User, payload: dict, counts: ImportCounts) -> None:
    """Calendar data, but only into teams that already exist here and that
    this user may edit. Anything else is named in `skipped_teams` rather
    than being invented or silently dropped."""
    allowed_ids = set(await editable_team_ids(db, user))
    teams = (await db.execute(select(Team))).scalars().all()
    team_id_by_key = {t.key: t.id for t in teams if t.id in allowed_ids}

    wanted_keys = {row.get("key") for row in (payload.get("teams") or []) if row.get("key")}
    counts.skipped_teams = sorted(k for k in wanted_keys if k not in team_id_by_key)

    # --- apps ---
    app_rows = [r for r in (payload.get("apps") or []) if r.get("team_key") in team_id_by_key]
    existing_apps = (await db.execute(select(AppEntity))).scalars().all()
    app_by_key = {(a.team_id, a.name): a for a in existing_apps}
    app_id_map: dict[int, int] = {}
    for row in app_rows:
        team_id = team_id_by_key[row["team_key"]]
        key = (team_id, row.get("name") or "")
        found = app_by_key.get(key)
        if found is None:
            found = AppEntity(team_id=team_id, name=row.get("name") or "App", description=row.get("description") or "")
            db.add(found)
            await db.flush()
            app_by_key[key] = found
            counts.apps += 1
        app_id_map[row["id"]] = found.id

    # --- releases ---
    release_rows = [r for r in (payload.get("releases") or []) if r.get("app_id") in app_id_map]
    existing_releases = (await db.execute(select(Release))).scalars().all()
    release_by_key = {(r.app_id, r.name): r for r in existing_releases}
    release_id_map: dict[int, int] = {}
    for row in release_rows:
        app_id = app_id_map[row["app_id"]]
        key = (app_id, row.get("name") or "")
        found = release_by_key.get(key)
        if found is None:
            found = Release(app_id=app_id, name=row.get("name") or "R1")
            db.add(found)
            await db.flush()
            release_by_key[key] = found
            counts.releases += 1
        release_id_map[row["id"]] = found.id

    # --- tasks ---
    task_rows = [r for r in (payload.get("tasks") or []) if r.get("release_id") in release_id_map]
    if task_rows:
        existing_tasks = (
            (await db.execute(select(Task).where(Task.release_id.in_(set(release_id_map.values()))))).scalars().all()
        )
        seen_tasks = {(t.release_id, t.title, t.due_date) for t in existing_tasks}
        for row in task_rows:
            release_id = release_id_map[row["release_id"]]
            due = _parse_day(row.get("due_date"))
            key = (release_id, row.get("title") or "", due)
            if key in seen_tasks:
                continue
            seen_tasks.add(key)
            db.add(
                Task(
                    release_id=release_id,
                    title=row.get("title") or "Untitled",
                    due_date=due,
                    position=row.get("position") or 0,
                    environment=row.get("environment") or "prod",
                    status=row.get("status") or "pending",
                    is_skipped=bool(row.get("is_skipped")),
                    owner=row.get("owner") or "",
                    cr_number=row.get("cr_number") or "",
                    notes=row.get("notes") or "",
                    script_ref=row.get("script_ref") or "",
                    script_params=row.get("script_params") or {},
                )
            )
            counts.tasks += 1

    # --- release trains (+ rules and overrides) ---
    train_rows = [r for r in (payload.get("release_trains") or []) if r.get("team_key") in team_id_by_key]
    existing_trains = (await db.execute(select(RecurringTask))).scalars().all()
    train_by_key = {t.key: t for t in existing_trains}
    train_id_map: dict[int, int] = {}
    for row in train_rows:
        key = row.get("key") or ""
        found = train_by_key.get(key)
        if found is None:
            found = RecurringTask(
                key=key,
                team_id=team_id_by_key[row["team_key"]],
                app_name=row.get("app_name") or "General",
                title_template=row.get("title_template") or "Release R{n}",
                start_number=row.get("start_number") or 1,
                environment=row.get("environment") or "prod",
                owner=row.get("owner") or "",
                script_ref=row.get("script_ref") or "",
                script_params=row.get("script_params") or {},
                end_date=_parse_day(row.get("end_date")),
            )
            db.add(found)
            await db.flush()
            train_by_key[key] = found
            counts.release_trains += 1
        train_id_map[row["id"]] = found.id

    if train_id_map:
        target_ids = set(train_id_map.values())
        existing_rules = (
            (await db.execute(select(RecurrenceRule).where(RecurrenceRule.recurring_task_id.in_(target_ids))))
            .scalars()
            .all()
        )
        seen_rules = {(r.recurring_task_id, r.effective_from) for r in existing_rules}
        for row in payload.get("recurrence_rules") or []:
            train_id = train_id_map.get(row.get("recurring_task_id"))
            effective = _parse_day(row.get("effective_from"))
            if train_id is None or effective is None:
                continue
            if (train_id, effective) in seen_rules:
                continue
            seen_rules.add((train_id, effective))
            db.add(
                RecurrenceRule(
                    recurring_task_id=train_id,
                    effective_from=effective,
                    interval_weeks=row.get("interval_weeks") or 2,
                    start_number=row.get("start_number"),
                )
            )
            counts.recurrence_rules += 1

        existing_overrides = (
            (await db.execute(select(OccurrenceOverride).where(OccurrenceOverride.recurring_task_id.in_(target_ids))))
            .scalars()
            .all()
        )
        seen_overrides = {(o.recurring_task_id, o.occurrence_date) for o in existing_overrides}
        for row in payload.get("occurrence_overrides") or []:
            train_id = train_id_map.get(row.get("recurring_task_id"))
            occurrence = _parse_day(row.get("occurrence_date"))
            if train_id is None or occurrence is None:
                continue
            if (train_id, occurrence) in seen_overrides:
                continue
            seen_overrides.add((train_id, occurrence))
            db.add(
                OccurrenceOverride(
                    recurring_task_id=train_id,
                    occurrence_date=occurrence,
                    title=row.get("title"),
                    status=row.get("status"),
                    notes=row.get("notes"),
                    cr_number=row.get("cr_number"),
                    skipped=bool(row.get("skipped")),
                    position=row.get("position"),
                    override_date=_parse_day(row.get("override_date")),
                )
            )
            counts.occurrence_overrides += 1


async def import_archive(db: AsyncSession, user: User, payload: dict) -> ImportCounts:
    """Merge an archive into this deployment for `user`. Never updates,
    never deletes; re-running it is a no-op."""
    if not isinstance(payload, dict):
        raise UserSyncError("That archive is not in a format Thanos can read.")
    if payload.get("format") != ARCHIVE_FORMAT:
        raise UserSyncError(
            f"That archive was written in format {payload.get('format')!r}, but this Thanos reads "
            f"format {ARCHIVE_FORMAT}."
        )

    counts = ImportCounts()
    await _merge_notes(db, user, payload, counts)
    await _merge_todos(db, user, payload, counts)
    await _merge_team_data(db, user, payload, counts)
    # One commit for the whole merge: a pull that half-applied would leave
    # to-do items pointing at folders that were rolled back.
    await db.commit()
    return counts


# --------------------------------------------------------------------------
# Bucket operations
# --------------------------------------------------------------------------


def validate_object_name(name: str) -> str:
    candidate = (name or "").strip()
    if not OBJECT_NAME_RE.match(candidate):
        raise UserSyncError(f"'{candidate}' is not a valid personal archive name.")
    return candidate


def archive_name(user_id: int, username: str, now: datetime | None = None) -> str:
    # Microsecond precision (not just seconds): two pushes for the same user
    # within the same second - an overlapping scheduled sync and a manual
    # push, or two open tabs - would otherwise generate the identical
    # object name and silently overwrite each other in the bucket.
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d-%H%M%S%fZ")
    return f"{ARCHIVE_PREFIX}{user_folder(user_id, username)}-{stamp}{ARCHIVE_SUFFIX}"


def _encode(payload: dict) -> bytes:
    return gzip.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _decode(raw: bytes) -> dict:
    try:
        text = gzip.decompress(raw).decode("utf-8")
    except (OSError, EOFError, UnicodeDecodeError) as exc:
        raise UserSyncError("That archive is corrupt or is not a Thanos personal archive.") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise UserSyncError("That archive is not readable JSON.") from exc


async def list_objects(db: AsyncSession, user: User) -> list[RemoteObject]:
    destination = await effective_destination(db, user)
    result = await cloud_backup.run_gcloud(
        ["ls", "-l", f"{destination.uri}/{ARCHIVE_PREFIX}*{ARCHIVE_SUFFIX}"], timeout=120
    )
    if not result.ok:
        combined = f"{result.stderr}{result.stdout}".lower()
        if "matched no objects" in combined or "no urls matched" in combined:
            return []
        raise UserSyncError(str(cloud_backup._fail("Listing your bucket folder", result)))

    objects: list[RemoteObject] = []
    for parsed in cloud_backup.parse_ls_long(result.stdout, name_pattern=OBJECT_NAME_RE):
        parsed.is_latest = parsed.name == LATEST_NAME
        objects.append(parsed)
    timestamped = sorted((o for o in objects if not o.is_latest), key=lambda o: o.name, reverse=True)
    return [o for o in objects if o.is_latest] + timestamped


async def _push_unlocked(db: AsyncSession, user: User, workdir: Path) -> dict:
    """Write this user's archive to their destination, refresh the `latest`
    pointer, and prune old copies."""
    destination = await effective_destination(db, user)
    payload = await build_archive(db, user)
    name = archive_name(user.id, user.username)
    local = workdir / name
    local.write_bytes(_encode(payload))
    size = local.stat().st_size

    state = await get_state(db, user)
    try:
        upload = await cloud_backup.run_gcloud(["cp", str(local), f"{destination.uri}/{name}"])
        if not upload.ok:
            raise UserSyncError(str(cloud_backup._fail("Uploading your data", upload)))
        # Server-side copy rather than a second upload: cheaper, and it
        # cannot produce a `latest` whose bytes differ from the archive it
        # is supposed to point at.
        pointer = await cloud_backup.run_gcloud(["cp", f"{destination.uri}/{name}", f"{destination.uri}/{LATEST_NAME}"])
        if not pointer.ok:
            raise UserSyncError(str(cloud_backup._fail("Updating the 'latest' pointer", pointer)))
    except UserSyncError as exc:
        state.last_error = str(exc)[: cloud_backup.ERROR_TEXT_LIMIT]
        await db.commit()
        raise

    pruned = await _prune(destination.uri)
    state.last_push_at = datetime.now(timezone.utc)
    state.last_object = name
    state.last_size_bytes = size
    state.last_error = ""
    await db.commit()

    log.info("user_sync.pushed", user=user.username, object=name, size=size, destination=destination.source)
    return {
        "object_name": name,
        "size_bytes": size,
        "destination": destination.uri,
        "destination_kind": destination.source,
        "pruned": pruned,
    }


async def _prune(base: str) -> list[str]:
    """Keep the newest MAX_KEEP timestamped archives. The `latest` pointer
    is never pruned - it is the object "restore my data" reaches for when
    the user has no idea what today's timestamp is."""
    result = await cloud_backup.run_gcloud(["ls", "-l", f"{base}/{ARCHIVE_PREFIX}*{ARCHIVE_SUFFIX}"], timeout=120)
    if not result.ok:
        return []
    objects = [
        o for o in cloud_backup.parse_ls_long(result.stdout, name_pattern=OBJECT_NAME_RE) if o.name != LATEST_NAME
    ]
    objects.sort(key=lambda o: o.name, reverse=True)
    removed: list[str] = []
    for obj in objects[MAX_KEEP:]:
        deletion = await cloud_backup.run_gcloud(["rm", obj.uri], timeout=180)
        if deletion.ok:
            removed.append(obj.name)
        else:
            # A failed prune is untidy, not dangerous - the push itself
            # already succeeded, so it must not be reported as a failure.
            log.warning("user_sync.prune_failed", object=obj.name, error=deletion.stderr.strip()[:200])
    return removed


async def _pull_unlocked(db: AsyncSession, user: User, name: str, workdir: Path) -> ImportCounts:
    """Download one archive and merge it into this deployment."""
    destination = await effective_destination(db, user)
    safe_name = validate_object_name(name)
    local = workdir / safe_name
    result = await cloud_backup.run_gcloud(["cp", f"{destination.uri}/{safe_name}", str(local)])
    if not result.ok:
        raise UserSyncError(str(cloud_backup._fail("Downloading your data", result)))
    if not local.is_file():
        raise UserSyncError("The download reported success but produced no file.")
    size = local.stat().st_size
    if size > MAX_ARCHIVE_BYTES:
        # Checked before reading: a pull parses the whole document into
        # memory, so an oversized object has to be refused, not survived.
        raise UserSyncError(f"That archive is {size} bytes, larger than the {MAX_ARCHIVE_BYTES}-byte limit.")

    counts = await import_archive(db, user, _decode(local.read_bytes()))
    state = await get_state(db, user)
    state.last_pull_at = datetime.now(timezone.utc)
    state.last_object = safe_name
    state.last_error = ""
    await db.commit()
    log.info("user_sync.pulled", user=user.username, object=safe_name, counts=counts.as_dict())
    return counts


async def _delete_object_unlocked(db: AsyncSession, user: User, name: str) -> None:
    destination = await effective_destination(db, user)
    safe_name = validate_object_name(name)
    result = await cloud_backup.run_gcloud(["rm", f"{destination.uri}/{safe_name}"], timeout=180)
    if not result.ok:
        raise UserSyncError(str(cloud_backup._fail("Deleting the archive", result)))


async def push(db: AsyncSession, user: User, workdir: Path) -> dict:
    """Write this user's archive to their destination, refresh the `latest`
    pointer, and prune old copies. Serialised per user - see `_user_locks`."""
    async with _lock_for(user.id):
        return await _push_unlocked(db, user, workdir)


async def pull(db: AsyncSession, user: User, name: str, workdir: Path) -> ImportCounts:
    """Download one archive and merge it into this deployment. Serialised
    per user so it cannot interleave with that user's own push."""
    async with _lock_for(user.id):
        return await _pull_unlocked(db, user, name, workdir)


async def delete_object(db: AsyncSession, user: User, name: str) -> None:
    """Remove one archive from the user's destination. Serialised per user
    so it cannot delete an object a concurrent push is still writing."""
    async with _lock_for(user.id):
        await _delete_object_unlocked(db, user, name)


#: Re-exported so callers of this module never have to reach into
#: cloud_backup for half of the bucket surface. Both apply identically to
#: personal destinations - a gs:// URI is a gs:// URI.
normalize_uri = cloud_backup.normalize_uri
check_access = cloud_backup.check_access


async def state_to_dict(db: AsyncSession, user: User) -> dict:
    state = await get_state(db, user)
    try:
        destination = await effective_destination(db, user)
        uri, kind, configured = destination.uri, destination.source, True
        error = ""
    except (UserSyncError, CloudBackupError) as exc:
        uri, kind, configured = "", "none", False
        error = str(exc)
    return {
        "bucket_uri": state.bucket_uri,
        "effective_uri": uri,
        "destination_kind": kind,
        "configured": configured,
        "configuration_error": error,
        "auto_push": state.auto_push,
        "last_push_at": _iso(state.last_push_at),
        "last_pull_at": _iso(state.last_pull_at),
        "last_object": state.last_object,
        "last_size_bytes": state.last_size_bytes,
        "last_error": state.last_error,
    }
