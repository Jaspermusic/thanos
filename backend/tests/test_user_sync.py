"""Per-user bucket sync: export shape, merge semantics, and destination rules.

The bucket itself is faked - these tests are about what goes into an
archive and what a pull does to a database that already has data in it,
which is where the real risk lives.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select

from app import database as db_module
from app.models.note import Note
from app.models.recurring import OccurrenceOverride, RecurrenceRule, RecurringTask
from app.models.task import AppEntity, Release, Task
from app.models.team import Team, TeamMembership
from app.models.todo import TodoFolder, TodoItem
from app.models.user import User
from app.security import hash_password
from app.services import cloud_backup, user_sync
from app.services.user_sync import UserSyncError


@pytest_asyncio.fixture
async def db_session(client):
    """A session against the same isolated test database the app is using.

    Depends on `client` purely for its side effect: that fixture points
    `db_module` at a per-test sqlite file and runs the app's lifespan, so
    the schema exists and nothing here touches real runtime data.
    """
    del client
    async with db_module.SessionLocal() as session:
        yield session


async def _make_user(db, username: str, role: str = "operator") -> User:
    user = User(username=username, hashed_password=hash_password("x"), role=role, is_active=True)
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _make_team(db, key: str, user: User | None = None, role: str = "editor") -> Team:
    team = Team(key=key, name=key.title())
    db.add(team)
    await db.commit()
    await db.refresh(team)
    if user is not None:
        db.add(TeamMembership(team_id=team.id, user_id=user.id, role=role))
        await db.commit()
    return team


# --------------------------------------------------------------------------
# Destination resolution
# --------------------------------------------------------------------------


def test_user_folder_is_derived_not_supplied():
    # Two different accounts must never collapse onto one folder, and an
    # email address has to survive the trip. The numeric id is what
    # actually guarantees uniqueness now - two accounts whose usernames
    # collapse to the same slug (e.g. "alice+ops" / "alice@ops", both '+'
    # and '@' collapsing to '-') still land in different folders.
    assert user_sync.user_folder(1, "Jasper.P@sabre.com") == "1-jasper.p-sabre.com"
    assert user_sync.user_folder(1, "a@x.com") != user_sync.user_folder(2, "b@x.com")
    assert user_sync.user_folder(1, "alice+ops") != user_sync.user_folder(2, "alice@ops")


def test_user_folder_falls_back_to_the_id_when_the_slug_is_empty():
    # A username that collapses to nothing (all-punctuation) still yields a
    # valid, unique-per-account folder rather than raising or colliding.
    assert user_sync.user_folder(7, "///") == "7"


async def test_personal_bucket_wins_over_the_admin_fallback(db_session):
    user = await _make_user(db_session, "solo@x.com")
    state = await user_sync.get_state(db_session, user)
    state.bucket_uri = "gs://my-own-bucket/thanos"
    await db_session.commit()

    destination = await user_sync.effective_destination(db_session, user)
    assert destination.source == "personal"
    assert destination.uri == "gs://my-own-bucket/thanos"


async def test_blank_bucket_falls_back_to_a_folder_under_the_admin_bucket(db_session):
    user = await _make_user(db_session, "fallback@x.com")
    admin_state = await cloud_backup.get_state(db_session)
    admin_state.bucket_uri = "gs://shared-bucket/atsev2/thanos-data"
    await db_session.commit()

    destination = await user_sync.effective_destination(db_session, user)
    assert destination.source == "shared"
    assert destination.uri == f"gs://shared-bucket/atsev2/thanos-data/users/{user.id}-fallback-x.com"


async def test_no_bucket_anywhere_is_an_error_not_a_silent_noop(db_session):
    user = await _make_user(db_session, "nobucket@x.com")
    admin_state = await cloud_backup.get_state(db_session)
    admin_state.bucket_uri = ""
    await db_session.commit()

    with pytest.raises(UserSyncError):
        await user_sync.effective_destination(db_session, user)

    status = await user_sync.state_to_dict(db_session, user)
    assert status["configured"] is False
    assert status["configuration_error"]


# --------------------------------------------------------------------------
# Export scope
# --------------------------------------------------------------------------


async def test_archive_carries_notes_todos_and_editable_team_data(db_session):
    user = await _make_user(db_session, "owner@x.com")
    team = await _make_team(db_session, "alpha", user, "editor")

    db_session.add(
        Note(user_id=user.id, title="Runbook", content="steps", tags="ops,prod", table_data={"columns": [], "rows": []})
    )
    folder = TodoFolder(user_id=user.id, name="Work")
    db_session.add(folder)
    await db_session.flush()
    db_session.add(TodoItem(folder_id=folder.id, title="Ship it"))

    app = AppEntity(name="ATSEv2", team_id=team.id)
    db_session.add(app)
    await db_session.flush()
    release = Release(app_id=app.id, name="R14")
    db_session.add(release)
    await db_session.flush()
    db_session.add(Task(release_id=release.id, title="Create CR", due_date=date(2026, 3, 2)))

    train = RecurringTask(key="alpha-train", team_id=team.id, app_name="ATSEv2", title_template="ATSEv2 R{n}")
    db_session.add(train)
    await db_session.flush()
    db_session.add(RecurrenceRule(recurring_task_id=train.id, effective_from=date(2026, 1, 5), interval_weeks=2))
    await db_session.commit()

    archive = await user_sync.build_archive(db_session, user)

    assert archive["format"] == user_sync.ARCHIVE_FORMAT
    assert [n["title"] for n in archive["notes"]] == ["Runbook"]
    # tags is a comma-separated string in the model; a list here would blow
    # up on import.
    assert archive["notes"][0]["tags"] == "ops,prod"
    assert archive["notes"][0]["table_data"] == {"columns": [], "rows": []}
    assert [f["name"] for f in archive["todo_folders"]] == ["Work"]
    assert [i["title"] for i in archive["todo_items"]] == ["Ship it"]
    assert [t["key"] for t in archive["teams"]] == ["alpha"]
    assert [a["name"] for a in archive["apps"]] == ["ATSEv2"]
    assert [r["name"] for r in archive["releases"]] == ["R14"]
    assert [t["title"] for t in archive["tasks"]] == ["Create CR"]
    assert [t["key"] for t in archive["release_trains"]] == ["alpha-train"]
    assert len(archive["recurrence_rules"]) == 1


async def test_viewer_only_team_data_is_left_out_of_the_archive(db_session):
    """A read-only member carrying a team's calendar to another deployment
    is exfiltration, not a backup."""
    user = await _make_user(db_session, "viewer@x.com")
    team = await _make_team(db_session, "beta", user, "viewer")
    app = AppEntity(name="Secret", team_id=team.id)
    db_session.add(app)
    await db_session.commit()

    archive = await user_sync.build_archive(db_session, user)
    assert archive["teams"] == []
    assert archive["apps"] == []


async def test_admin_archive_covers_every_team(db_session):
    admin = await _make_user(db_session, "boss@x.com", role="admin")
    await _make_team(db_session, "gamma")
    archive = await user_sync.build_archive(db_session, admin)
    assert [t["key"] for t in archive["teams"]] == ["gamma"]


# --------------------------------------------------------------------------
# Import: merge semantics
# --------------------------------------------------------------------------


async def test_pull_into_an_empty_database_recreates_everything(db_session):
    source = await _make_user(db_session, "from@x.com")
    team = await _make_team(db_session, "delta", source, "editor")
    db_session.add(Note(user_id=source.id, title="Runbook", content="body"))
    folder = TodoFolder(user_id=source.id, name="Work")
    db_session.add(folder)
    await db_session.flush()
    child = TodoFolder(user_id=source.id, name="Notes", parent_id=folder.id)
    db_session.add(child)
    await db_session.flush()
    db_session.add(TodoItem(folder_id=child.id, title="Ship it"))
    app = AppEntity(name="ATSEv2", team_id=team.id)
    db_session.add(app)
    await db_session.flush()
    release = Release(app_id=app.id, name="R14")
    db_session.add(release)
    await db_session.flush()
    db_session.add(Task(release_id=release.id, title="Create CR", due_date=date(2026, 3, 2)))
    await db_session.commit()

    archive = await user_sync.build_archive(db_session, source)

    # A different account on the same deployment stands in for "the other
    # server" - same code path, and it proves nothing leaks across users.
    target = await _make_user(db_session, "to@x.com")
    db_session.add(TeamMembership(team_id=team.id, user_id=target.id, role="editor"))
    await db_session.commit()

    counts = await user_sync.import_archive(db_session, target, archive)

    assert counts.notes == 1
    assert counts.todo_folders == 2
    assert counts.todo_items == 1
    # The app/release/task already exist on this deployment (same team), so
    # a merge must reuse them rather than duplicate.
    assert counts.apps == 0
    assert counts.tasks == 0
    assert counts.skipped_teams == []

    folders = (await db_session.execute(select(TodoFolder).where(TodoFolder.user_id == target.id))).scalars().all()
    assert sorted(f.name for f in folders) == ["Notes", "Work"]
    # The nesting has to survive; a flattened tree is silent data damage.
    nested = next(f for f in folders if f.name == "Notes")
    parent = next(f for f in folders if f.name == "Work")
    assert nested.parent_id == parent.id


async def test_pulling_the_same_archive_twice_changes_nothing(db_session):
    """The single most important property: a pull is safe to repeat."""
    user = await _make_user(db_session, "idem@x.com")
    team = await _make_team(db_session, "epsilon", user, "editor")
    db_session.add(Note(user_id=user.id, title="Runbook", content="body"))
    folder = TodoFolder(user_id=user.id, name="Work")
    db_session.add(folder)
    await db_session.flush()
    db_session.add(TodoItem(folder_id=folder.id, title="Ship it"))
    app = AppEntity(name="ATSEv2", team_id=team.id)
    db_session.add(app)
    await db_session.flush()
    release = Release(app_id=app.id, name="R14")
    db_session.add(release)
    await db_session.flush()
    db_session.add(Task(release_id=release.id, title="Create CR", due_date=date(2026, 3, 2)))
    train = RecurringTask(key="eps-train", team_id=team.id, app_name="A", title_template="A R{n}")
    db_session.add(train)
    await db_session.flush()
    db_session.add(RecurrenceRule(recurring_task_id=train.id, effective_from=date(2026, 1, 5)))
    db_session.add(OccurrenceOverride(recurring_task_id=train.id, occurrence_date=date(2026, 1, 5), skipped=True))
    await db_session.commit()

    archive = await user_sync.build_archive(db_session, user)

    first = await user_sync.import_archive(db_session, user, archive)
    second = await user_sync.import_archive(db_session, user, archive)

    assert first.as_dict() == second.as_dict()
    for field_name, value in second.as_dict().items():
        if field_name != "skipped_teams":
            assert value == 0, f"{field_name} was re-created on the second pull"

    notes = (await db_session.execute(select(Note))).scalars().all()
    assert len(notes) == 1
    items = (await db_session.execute(select(TodoItem))).scalars().all()
    assert len(items) == 1
    overrides = (await db_session.execute(select(OccurrenceOverride))).scalars().all()
    assert len(overrides) == 1


async def test_merge_never_deletes_or_overwrites_local_data(db_session):
    user = await _make_user(db_session, "keep@x.com")
    db_session.add(Note(user_id=user.id, title="Local only", content="do not touch"))
    await db_session.commit()

    payload = {
        "format": user_sync.ARCHIVE_FORMAT,
        "notes": [{"title": "Incoming", "content": "new", "created_at": "2026-01-01T00:00:00+00:00"}],
    }
    await user_sync.import_archive(db_session, user, payload)

    notes = (await db_session.execute(select(Note).where(Note.user_id == user.id))).scalars().all()
    assert sorted(n.title for n in notes) == ["Incoming", "Local only"]
    assert next(n for n in notes if n.title == "Local only").content == "do not touch"


async def test_same_folder_name_under_different_parents_stays_distinct(db_session):
    """'Work/Notes' and 'Personal/Notes' are two folders, not one."""
    user = await _make_user(db_session, "paths@x.com")
    payload = {
        "format": user_sync.ARCHIVE_FORMAT,
        "todo_folders": [
            {"id": 1, "parent_id": None, "name": "Work"},
            {"id": 2, "parent_id": None, "name": "Personal"},
            {"id": 3, "parent_id": 1, "name": "Notes"},
            {"id": 4, "parent_id": 2, "name": "Notes"},
        ],
        "todo_items": [
            {"folder_id": 3, "title": "work item"},
            {"folder_id": 4, "title": "home item"},
        ],
    }
    counts = await user_sync.import_archive(db_session, user, payload)
    assert counts.todo_folders == 4
    assert counts.todo_items == 2


async def test_a_cyclic_folder_chain_terminates(db_session):
    """A hand-edited archive must not recurse until the stack blows."""
    user = await _make_user(db_session, "cycle@x.com")
    payload = {
        "format": user_sync.ARCHIVE_FORMAT,
        "todo_folders": [
            {"id": 1, "parent_id": 2, "name": "A"},
            {"id": 2, "parent_id": 1, "name": "B"},
        ],
    }
    counts = await user_sync.import_archive(db_session, user, payload)
    assert counts.todo_folders >= 1


async def test_team_data_for_an_unknown_team_is_reported_not_invented(db_session):
    user = await _make_user(db_session, "noteam@x.com")
    payload = {
        "format": user_sync.ARCHIVE_FORMAT,
        "teams": [{"key": "ghost", "name": "Ghost"}],
        "apps": [{"id": 1, "team_key": "ghost", "name": "Nope"}],
        "notes": [{"title": "Mine", "created_at": "2026-01-01T00:00:00+00:00"}],
    }
    counts = await user_sync.import_archive(db_session, user, payload)

    assert counts.skipped_teams == ["ghost"]
    assert counts.apps == 0
    assert (await db_session.execute(select(AppEntity))).scalars().all() == []
    # Personal data still lands - one unknown team must not abort the pull.
    assert counts.notes == 1


async def test_a_viewer_cannot_pull_data_into_someone_elses_team(db_session):
    user = await _make_user(db_session, "sneaky@x.com")
    team = await _make_team(db_session, "locked", user, "viewer")
    payload = {
        "format": user_sync.ARCHIVE_FORMAT,
        "teams": [{"key": "locked", "name": "Locked"}],
        "apps": [{"id": 1, "team_key": "locked", "name": "Injected"}],
    }
    counts = await user_sync.import_archive(db_session, user, payload)

    assert counts.skipped_teams == ["locked"]
    apps = (await db_session.execute(select(AppEntity).where(AppEntity.team_id == team.id))).scalars().all()
    assert apps == []


async def test_a_team_note_lands_back_on_its_team(db_session):
    user = await _make_user(db_session, "shared@x.com")
    team = await _make_team(db_session, "zeta", user, "editor")
    payload = {
        "format": user_sync.ARCHIVE_FORMAT,
        "notes": [{"title": "Team runbook", "team_key": "zeta", "created_at": "2026-01-01T00:00:00+00:00"}],
    }
    await user_sync.import_archive(db_session, user, payload)
    note = (await db_session.execute(select(Note))).scalars().one()
    assert note.team_id == team.id


async def test_a_team_note_for_an_unreachable_team_becomes_personal(db_session):
    """Keeping the team id would point the note at whatever team happens to
    hold that id here - a note that loads for the wrong people, or nobody."""
    user = await _make_user(db_session, "orphan@x.com")
    payload = {
        "format": user_sync.ARCHIVE_FORMAT,
        "notes": [{"title": "Orphan", "team_key": "ghost", "created_at": "2026-01-01T00:00:00+00:00"}],
    }
    await user_sync.import_archive(db_session, user, payload)
    note = (await db_session.execute(select(Note))).scalars().one()
    assert note.team_id is None
    assert note.user_id == user.id


async def test_an_archive_from_a_future_format_is_refused(db_session):
    user = await _make_user(db_session, "future@x.com")
    with pytest.raises(UserSyncError):
        await user_sync.import_archive(db_session, user, {"format": 999, "notes": []})


async def test_a_non_dict_payload_is_refused(db_session):
    user = await _make_user(db_session, "junk@x.com")
    with pytest.raises(UserSyncError):
        await user_sync.import_archive(db_session, user, ["not", "an", "archive"])


# --------------------------------------------------------------------------
# Object naming and encoding
# --------------------------------------------------------------------------


def test_object_names_reject_traversal_and_wildcards():
    for bad in ["../etc/passwd", "thanos-user-*.json.gz", "thanos-data-2026.tar.gz", "", "thanos-user-a/b.json.gz"]:
        with pytest.raises(UserSyncError):
            user_sync.validate_object_name(bad)


def test_a_generated_archive_name_passes_its_own_validator():
    name = user_sync.archive_name(1, "jasper.p@sabre.com", datetime(2026, 3, 2, 9, 5, 0, tzinfo=timezone.utc))
    assert name == "thanos-user-1-jasper.p-sabre.com-20260302-090500000000Z.json.gz"
    assert user_sync.validate_object_name(name) == name


def test_two_archive_names_in_the_same_second_never_collide():
    # A scheduled sync overlapping a manual push, or two open tabs, must not
    # silently overwrite each other in the bucket.
    t = datetime(2026, 3, 2, 9, 5, 0, 123456, tzinfo=timezone.utc)
    a = user_sync.archive_name(1, "jasper.p@sabre.com", t)
    b = user_sync.archive_name(1, "jasper.p@sabre.com", t.replace(microsecond=654321))
    assert a != b


def test_the_latest_pointer_is_a_valid_name():
    assert user_sync.validate_object_name(user_sync.LATEST_NAME) == user_sync.LATEST_NAME


def test_encode_decode_round_trips():
    payload = {"format": user_sync.ARCHIVE_FORMAT, "notes": [{"title": "unicode ✓"}]}
    assert user_sync._decode(user_sync._encode(payload)) == payload


def test_corrupt_bytes_produce_a_readable_error_not_a_traceback():
    with pytest.raises(UserSyncError):
        user_sync._decode(b"definitely not gzip")


def test_the_shared_parser_can_read_personal_archive_listings():
    """parse_ls_long was parameterised for this; if the default pattern
    leaked through, personal archives would list as empty."""
    output = (
        "  1234  2026-03-02T09:05:00Z  gs://b/p/thanos-user-me-20260302-090500Z.json.gz\n"
        "  5678  2026-03-02T09:06:00Z  gs://b/p/thanos-user-latest.json.gz\n"
        "     9  2026-03-02T09:07:00Z  gs://b/p/unrelated.txt\n"
        "TOTAL: 3 objects, 6921 bytes\n"
    )
    objects = cloud_backup.parse_ls_long(
        output, name_pattern=user_sync.OBJECT_NAME_RE, latest_name=user_sync.LATEST_NAME
    )
    assert [o.name for o in objects] == [
        "thanos-user-latest.json.gz",
        "thanos-user-me-20260302-090500Z.json.gz",
    ]
    assert objects[0].is_latest is True
    assert objects[1].size_bytes == 1234


def test_the_default_parser_behaviour_is_unchanged():
    output = "  10  2026-03-02T09:05:00Z  gs://b/p/thanos-data-20260302-090500Z.tar.gz\nTOTAL: 1 objects, 10 bytes\n"
    assert [o.name for o in cloud_backup.parse_ls_long(output)] == ["thanos-data-20260302-090500Z.tar.gz"]


# --------------------------------------------------------------------------
# Push / pull through a fake bucket
# --------------------------------------------------------------------------


class FakeBucket:
    """Enough of `gcloud storage` to exercise push/pull end to end."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.commands: list[list[str]] = []

    async def run(self, args: list[str], timeout: int | None = None):
        del timeout
        self.commands.append(args)
        assert "-q" not in args, "-q is not a gcloud flag; gcloud uses the global --quiet"
        verb = args[0]
        if verb == "ls":
            pattern = args[-1]
            base, _, tail = pattern.rpartition("/")
            prefix, _, suffix = tail.partition("*")
            hits = [n for n in self.objects if n.startswith(prefix) and n.endswith(suffix)]
            if not hits:
                return cloud_backup.CommandResult(
                    ok=False,
                    stderr="ERROR: (gcloud.storage.ls) One or more URLs matched no objects.",
                    returncode=1,
                )
            lines = [f"  {len(self.objects[n])}  2026-03-02T09:05:00Z  {base}/{n}" for n in sorted(hits)]
            return cloud_backup.CommandResult(ok=True, stdout="\n".join(lines) + "\nTOTAL: 1 objects\n", returncode=0)
        if verb == "cp":
            src, dst = args[1], args[2]
            if src.startswith("gs://") and dst.startswith("gs://"):
                # Server-side copy - this is how the `latest` pointer is
                # refreshed, so it must produce byte-identical contents.
                name = src.rsplit("/", 1)[-1]
                if name not in self.objects:
                    return cloud_backup.CommandResult(ok=False, stderr="not found: 404.", returncode=1)
                self.objects[dst.rsplit("/", 1)[-1]] = self.objects[name]
            elif src.startswith("gs://"):
                name = src.rsplit("/", 1)[-1]
                if name not in self.objects:
                    return cloud_backup.CommandResult(ok=False, stderr="not found: 404.", returncode=1)
                Path(dst).write_bytes(self.objects[name])
            elif dst.startswith("gs://"):
                self.objects[dst.rsplit("/", 1)[-1]] = Path(src).read_bytes()
            return cloud_backup.CommandResult(ok=True, returncode=0)
        if verb == "rm":
            self.objects.pop(args[1].rsplit("/", 1)[-1], None)
            return cloud_backup.CommandResult(ok=True, returncode=0)
        return cloud_backup.CommandResult(ok=False, stderr=f"unsupported: {verb}", returncode=2)


@pytest.fixture
def fake_bucket(monkeypatch):
    bucket = FakeBucket()
    monkeypatch.setattr(cloud_backup, "run_gcloud", bucket.run)
    return bucket


async def test_push_then_pull_round_trips_a_users_data(db_session, fake_bucket, tmp_path):
    user = await _make_user(db_session, "round@x.com")
    state = await user_sync.get_state(db_session, user)
    state.bucket_uri = "gs://mine/thanos"
    db_session.add(Note(user_id=user.id, title="Runbook", content="body", tags="ops"))
    folder = TodoFolder(user_id=user.id, name="Work")
    db_session.add(folder)
    await db_session.flush()
    db_session.add(TodoItem(folder_id=folder.id, title="Ship it"))
    await db_session.commit()

    result = await user_sync.push(db_session, user, tmp_path)

    assert result["destination_kind"] == "personal"
    assert result["size_bytes"] > 0
    # The archive plus the fixed pointer, whose bytes must match it exactly.
    assert user_sync.LATEST_NAME in fake_bucket.objects
    assert fake_bucket.objects[user_sync.LATEST_NAME] == fake_bucket.objects[result["object_name"]]

    refreshed = await user_sync.state_to_dict(db_session, user)
    assert refreshed["last_push_at"]
    assert refreshed["last_error"] == ""

    # Wipe the local side and pull it back.
    for note in (await db_session.execute(select(Note))).scalars().all():
        await db_session.delete(note)
    for item in (await db_session.execute(select(TodoItem))).scalars().all():
        await db_session.delete(item)
    for existing in (await db_session.execute(select(TodoFolder))).scalars().all():
        await db_session.delete(existing)
    await db_session.commit()

    counts = await user_sync.pull(db_session, user, user_sync.LATEST_NAME, tmp_path)
    assert counts.notes == 1
    assert counts.todo_folders == 1
    assert counts.todo_items == 1
    restored = (await db_session.execute(select(Note))).scalars().one()
    assert restored.content == "body"
    assert restored.tags == "ops"


async def test_listing_an_empty_folder_is_empty_not_an_error(db_session, fake_bucket, tmp_path):
    del tmp_path
    user = await _make_user(db_session, "empty@x.com")
    state = await user_sync.get_state(db_session, user)
    state.bucket_uri = "gs://mine/thanos"
    await db_session.commit()

    assert await user_sync.list_objects(db_session, user) == []


async def test_listing_ignores_the_deployments_full_backups(db_session, fake_bucket, tmp_path):
    """Personal and full-database archives can share one bucket; a user must
    never be offered a whole-deployment backup to 'pull'."""
    del tmp_path
    user = await _make_user(db_session, "mixed@x.com")
    state = await user_sync.get_state(db_session, user)
    state.bucket_uri = "gs://mine/thanos"
    await db_session.commit()
    fake_bucket.objects["thanos-user-mixed-20260302-090500Z.json.gz"] = b"x"
    fake_bucket.objects["thanos-data-20260302-090500Z.tar.gz"] = b"y"

    names = [o.name for o in await user_sync.list_objects(db_session, user)]
    assert names == ["thanos-user-mixed-20260302-090500Z.json.gz"]


async def test_a_failed_upload_is_recorded_on_the_status_row(db_session, monkeypatch, tmp_path):
    user = await _make_user(db_session, "broken@x.com")
    state = await user_sync.get_state(db_session, user)
    state.bucket_uri = "gs://mine/thanos"
    await db_session.commit()

    async def deny(args, timeout=None):
        del args, timeout
        return cloud_backup.CommandResult(ok=False, stderr="AccessDeniedException: 403 denied", returncode=1)

    monkeypatch.setattr(cloud_backup, "run_gcloud", deny)

    with pytest.raises(UserSyncError):
        await user_sync.push(db_session, user, tmp_path)

    status = await user_sync.state_to_dict(db_session, user)
    assert "403" in status["last_error"] or "denied" in status["last_error"].lower()
    assert status["last_push_at"] is None


async def test_push_prunes_old_archives_but_never_the_latest_pointer(db_session, fake_bucket, tmp_path):
    user = await _make_user(db_session, "prune@x.com")
    state = await user_sync.get_state(db_session, user)
    state.bucket_uri = "gs://mine/thanos"
    await db_session.commit()

    for i in range(user_sync.MAX_KEEP + 3):
        fake_bucket.objects[f"thanos-user-prune-2026030{0}-0000{i:02d}Z.json.gz"] = b"old"
    fake_bucket.objects[user_sync.LATEST_NAME] = b"pointer"

    result = await user_sync.push(db_session, user, tmp_path)

    assert result["pruned"]
    assert user_sync.LATEST_NAME in fake_bucket.objects
    remaining = [n for n in fake_bucket.objects if n != user_sync.LATEST_NAME]
    assert len(remaining) == user_sync.MAX_KEEP


async def test_an_oversized_archive_is_refused_before_it_is_parsed(db_session, fake_bucket, tmp_path, monkeypatch):
    user = await _make_user(db_session, "big@x.com")
    state = await user_sync.get_state(db_session, user)
    state.bucket_uri = "gs://mine/thanos"
    await db_session.commit()
    fake_bucket.objects[user_sync.LATEST_NAME] = b"x" * 64

    monkeypatch.setattr(user_sync, "MAX_ARCHIVE_BYTES", 8)
    with pytest.raises(UserSyncError, match="larger than"):
        await user_sync.pull(db_session, user, user_sync.LATEST_NAME, tmp_path)


# --------------------------------------------------------------------------
# The scheduled sweep
# --------------------------------------------------------------------------


async def test_the_sweep_pushes_only_users_who_opted_in(db_session, fake_bucket, monkeypatch):
    from app.services import scheduler as scheduler_module

    opted_in = await _make_user(db_session, "auto@x.com")
    opted_out = await _make_user(db_session, "manual@x.com")
    for user, auto in ((opted_in, True), (opted_out, False)):
        state = await user_sync.get_state(db_session, user)
        state.bucket_uri = "gs://mine/thanos"
        state.auto_push = auto
    await db_session.commit()

    pushed: list[str] = []

    async def record(db, user, workdir):
        del db, workdir
        pushed.append(user.username)
        return {}

    monkeypatch.setattr(user_sync, "push", record)
    await scheduler_module.user_sync_job()

    assert pushed == ["auto@x.com"]


async def test_one_users_broken_bucket_does_not_stop_the_others(db_session, monkeypatch):
    from app.services import scheduler as scheduler_module

    broken = await _make_user(db_session, "broken-auto@x.com")
    healthy = await _make_user(db_session, "healthy-auto@x.com")
    for user in (broken, healthy):
        state = await user_sync.get_state(db_session, user)
        state.bucket_uri = "gs://mine/thanos"
        state.auto_push = True
    await db_session.commit()

    pushed: list[str] = []

    async def flaky(db, user, workdir):
        del db, workdir
        if user.username == "broken-auto@x.com":
            raise UserSyncError("permission denied")
        pushed.append(user.username)
        return {}

    monkeypatch.setattr(user_sync, "push", flaky)
    await scheduler_module.user_sync_job()

    assert pushed == ["healthy-auto@x.com"]


async def test_a_deactivated_account_is_skipped_by_the_sweep(db_session, monkeypatch):
    from app.services import scheduler as scheduler_module

    user = await _make_user(db_session, "gone@x.com")
    state = await user_sync.get_state(db_session, user)
    state.bucket_uri = "gs://mine/thanos"
    state.auto_push = True
    user.is_active = False
    await db_session.commit()

    pushed: list[str] = []

    async def record(db, user, workdir):
        del db, workdir
        pushed.append(user.username)
        return {}

    monkeypatch.setattr(user_sync, "push", record)
    await scheduler_module.user_sync_job()

    assert pushed == []


# --------------------------------------------------------------------------
# HTTP surface
# --------------------------------------------------------------------------


async def test_the_routes_require_a_login(client):
    for method, path in (
        ("get", "/api/cloud/me/status"),
        ("get", "/api/cloud/me/objects"),
        ("post", "/api/cloud/me/push"),
        ("post", "/api/cloud/me/check"),
    ):
        resp = await getattr(client, method)(path)
        assert resp.status_code == 401, f"{method} {path} was reachable without a token"


async def test_status_and_settings_round_trip_over_http(client, admin_token):
    headers = {"Authorization": f"Bearer {admin_token}"}

    resp = await client.get("/api/cloud/me/status", headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["bucket_uri"] == ""

    resp = await client.put("/api/cloud/me/settings", json={"bucket_uri": "gs://mine/thanos/me"}, headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["bucket_uri"] == "gs://mine/thanos/me"
    assert body["destination_kind"] == "personal"
    assert body["effective_uri"] == "gs://mine/thanos/me"


async def test_a_malformed_bucket_is_rejected_at_save_time(client, admin_token):
    """Reported while the user is looking at the field, not hours later from
    a background job nobody is watching."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.put("/api/cloud/me/settings", json={"bucket_uri": "not-a-bucket"}, headers=headers)
    assert resp.status_code == 400
    assert "gs://" in resp.json()["detail"]


async def test_changing_bucket_clears_stale_health_from_the_old_one(client, admin_token, db_session):
    headers = {"Authorization": f"Bearer {admin_token}"}
    user = (await db_session.execute(select(User).where(User.username == "admin"))).scalar_one()
    state = await user_sync.get_state(db_session, user)
    state.bucket_uri = "gs://old/place"
    state.last_object = "thanos-user-old.json.gz"
    state.last_size_bytes = 999
    state.last_push_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    await db_session.commit()

    resp = await client.put("/api/cloud/me/settings", json={"bucket_uri": "gs://new/place"}, headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # A green "last pushed" against a bucket this user has never written to
    # would be a lie.
    assert body["last_push_at"] is None
    assert body["last_object"] == ""
    assert body["last_size_bytes"] == 0


async def test_pull_rejects_an_object_name_that_escapes_the_folder(client, admin_token):
    headers = {"Authorization": f"Bearer {admin_token}"}
    await client.put("/api/cloud/me/settings", json={"bucket_uri": "gs://mine/thanos"}, headers=headers)
    resp = await client.post("/api/cloud/me/pull", json={"object_name": "../../etc/passwd"}, headers=headers)
    assert resp.status_code == 400
