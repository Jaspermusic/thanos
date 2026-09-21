"""Off-site backup: push the entire Thanos dataset to a GCS bucket, and pull
it back down again.

**Why this exists.** Everything Thanos knows lives in one SQLite file on one
server (see database.py). Local snapshots under thanos_data/backups/ protect
against "someone deleted the wrong thing"; they protect against absolutely
nothing if the machine itself dies, is rebuilt, or is decommissioned - the
snapshots die with it. So on a fixed cadence (every 3 hours by default) this
module ships a full, consistent copy to a Google Cloud Storage bucket, and
gives the admin the reverse operation from the UI.

**The recovery story this is built around** - the one that has to work on a
bad day, from a new machine, without shell access:

    1. git clone the repo onto the new server
    2. ./run.sh start   (empty database, seed admin only)
    3. log in as admin -> Admin -> Off-site backup -> Restore
       (or "Restore latest from bucket", which needs no filename at all)

That is why the bucket URI is read from the environment on first boot: on a
brand-new machine the database is empty, so there is nowhere else for it to
come from. After that first boot the admin owns it from the UI.

**What's in an archive.** A gzipped tar containing:

    thanos.db        - a VACUUM INTO snapshot, consistent even though the
                       app is live and writing (see db_backup.snapshot_to)
    manifest.json    - what/when/where, plus a SHA-256 of thanos.db so a
                       truncated or corrupted download is caught *before*
                       anything touches the live database
    quarantine/*     - the recoverable per-team/per-user exports produced
                       by the admin "clear data" tools, which are real data
                       that exists nowhere else

Deliberately **not** included: `.env` (it holds the JWT signing key, the
seed admin password and the ServiceNow credentials - a bucket that half the
org can read is the wrong home for those), run logs (churny, reproducible,
and the audit log inside the DB is the durable record), and anything already
in git.

**Why shell out to `gcloud storage`** instead of using google-cloud-storage:
this box already runs the Google Cloud SDK from other SRE scripts with
ambient gcloud credentials, so there is nothing new to authenticate, no
service-account key file to store, and the command an admin sees in the
UI/logs is exactly the one they'd run by hand to check it. The library would
mean a new dependency *and* a new credential path to get wrong. Every
invocation uses `create_subprocess_exec` with an argument list - never a
shell string - so a bucket URI can't smuggle in a second command.

Bucket access is `gcloud storage` throughout: it is the supported surface
and is materially faster on large transfers than the legacy standalone
tool Google has since deprecated. Note that `--quiet` is a **global**
gcloud flag and must precede the `storage` surface name; the legacy `-q`
short form is not accepted at all (the fakes in the test-suite assert on
this, so a regression fails there rather than against a real bucket).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import tarfile
import tempfile
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import database as db_module
from app import features
from app.config import settings
from app.models.cloud_backup import SINGLETON_ID, CloudBackupState
from app.services import db_backup

log = structlog.get_logger()

ARCHIVE_PREFIX = "thanos-data-"
ARCHIVE_SUFFIX = ".tar.gz"
# A fixed-name copy of the newest archive. "Restore the latest" must work
# when the admin has no idea what today's timestamp is - and, more
# importantly, when they can't list the bucket for some reason but can
# still read one known object.
LATEST_NAME = f"{ARCHIVE_PREFIX}latest{ARCHIVE_SUFFIX}"
DB_MEMBER_NAME = "thanos.db"
MANIFEST_MEMBER_NAME = "manifest.json"
QUARANTINE_MEMBER_DIR = "quarantine"

# gs://<bucket>[/<prefix>] - bucket names are lowercase alphanumerics with
# dots/dashes/underscores; the optional prefix is restricted to characters
# that are unambiguous in a URL and in a shell transcript.
GS_URI_RE = re.compile(r"^gs://(?P<bucket>[a-z0-9][a-z0-9._-]{1,220}[a-z0-9])(?P<prefix>(?:/[A-Za-z0-9._-]+)*)/?$")
# Object *names* we will act on. Anchored and deliberately narrow: a name
# reaching delete/restore has to look exactly like something this module
# produced, so no path separators, no "..", no wildcards that gcloud would
# expand into "every object in the bucket".
OBJECT_NAME_RE = re.compile(rf"^{re.escape(ARCHIVE_PREFIX)}[A-Za-z0-9._-]{{1,80}}{re.escape(ARCHIVE_SUFFIX)}$")

MIN_INTERVAL_HOURS = 1
MAX_INTERVAL_HOURS = 24
MIN_KEEP = 2
MAX_KEEP = 500
# Cap on stderr text copied into the DB/API so one pathological gcloud
# failure can't bloat every response that reads the status row.
ERROR_TEXT_LIMIT = 1500

# Serialises every bucket operation. Pushes, restores and deletes all move
# the same files around; a cron tick landing in the middle of an admin's
# manual restore is exactly the kind of race that turns "we have backups"
# into "we had backups".
#
# This is deliberately the *same lock object* the local backup/restore path
# uses (db_backup.live_db_lock), because both paths ultimately read or
# replace the one live SQLite file. Two separate locks would each look
# correct in isolation while still allowing a scheduled push to snapshot a
# database that a local restore is concurrently swapping out.
_operation_lock = db_backup.live_db_lock


class CloudBackupError(Exception):
    """Any expected, reportable failure (bad config, gcloud missing,
    permission denied, corrupt archive). Raised with a message written for
    the admin reading it in the UI, not for a stack trace."""


@dataclass
class CommandResult:
    ok: bool
    stdout: str = ""
    stderr: str = ""
    returncode: int | None = None


@dataclass
class RemoteObject:
    name: str
    size_bytes: int
    updated_at: str | None
    uri: str
    is_latest: bool = False


@dataclass
class PushResult:
    object_name: str
    size_bytes: int
    duration_ms: int
    pruned: list[str] = field(default_factory=list)


@dataclass
class PullResult:
    object_name: str
    size_bytes: int
    manifest: dict
    local_snapshot: str


# --------------------------------------------------------------------------
# Configuration state
# --------------------------------------------------------------------------


def normalize_uri(uri: str) -> str:
    """Validate a `gs://bucket/prefix` destination and return it without a
    trailing slash. Raises CloudBackupError with an admin-readable message
    rather than a regex dump."""
    candidate = (uri or "").strip()
    if not candidate:
        raise CloudBackupError("No bucket configured. Set a destination like gs://my-bucket/atsev2/thanos-data.")
    if not GS_URI_RE.match(candidate):
        raise CloudBackupError(
            f"'{candidate}' is not a valid bucket destination. Expected gs://bucket-name/optional/path "
            "using only letters, numbers, dots, dashes and underscores."
        )
    # "." and ".." are legal object-name characters in GCS but mean
    # something else entirely to the tools that will later handle these
    # paths locally - reject them rather than reason about whose
    # normalisation rules win.
    segments = candidate.rstrip("/").split("/")[3:]
    if any(segment in {".", ".."} for segment in segments):
        raise CloudBackupError(f"'{candidate}' contains a '.' or '..' path segment, which is not allowed.")
    return candidate.rstrip("/")


async def get_state(db: AsyncSession) -> CloudBackupState:
    """Fetch the singleton settings/health row, creating it from the
    environment defaults on first use. Every caller goes through this, so
    there is exactly one place that decides what a fresh install looks
    like."""
    state = (await db.execute(select(CloudBackupState).limit(1))).scalar_one_or_none()
    if state is not None:
        return state

    # Local mode deliberately ignores the environment defaults. A laptop copy
    # started from a checkout that also carries a server .env would otherwise
    # boot with the SHARED bucket already configured and enabled, and would
    # start pushing one person's private data over the team's backups within
    # the hour. A personal deployment therefore always starts with the bucket
    # switched off and unset; the owner points it at their own folder from the
    # Admin page if and when they want off-site copies.
    local = features.is_local()
    state = CloudBackupState(
        id=SINGLETON_ID,
        enabled=False if local else settings.cloud_backup_enabled,
        bucket_uri="" if local else (settings.cloud_backup_uri or "").strip().rstrip("/"),
        interval_hours=_clamp(settings.cloud_backup_interval_hours, MIN_INTERVAL_HOURS, MAX_INTERVAL_HOURS),
        keep=_clamp(settings.cloud_backup_keep, MIN_KEEP, MAX_KEEP),
    )
    db.add(state)
    await db.commit()
    await db.refresh(state)
    log.info("cloud_backup.state_initialised", bucket_uri=state.bucket_uri, enabled=state.enabled)
    return state


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


def state_to_dict(state: CloudBackupState) -> dict:
    configured = bool((state.bucket_uri or "").strip())
    return {
        "enabled": state.enabled,
        "configured": configured,
        "bucket_uri": state.bucket_uri,
        "interval_hours": state.interval_hours,
        "keep": state.keep,
        "last_run_at": _iso(state.last_run_at),
        "last_success_at": _iso(state.last_success_at),
        "last_error": state.last_error or "",
        "last_object": state.last_object or "",
        "last_size_bytes": state.last_size_bytes,
        "last_duration_ms": state.last_duration_ms,
        "updated_at": _iso(state.updated_at),
        "updated_by": state.updated_by or "",
        "gcloud_path": settings.gcloud_path,
    }


def _iso(value: datetime | None) -> str | None:
    """Serialise as explicit UTC. SQLite round-trips DateTime columns
    tz-naive, and a timestamp with no zone marker is read by browsers as
    *local* time - which silently shifts every "last backup" reading by the
    viewer's UTC offset."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


# --------------------------------------------------------------------------
# gcloud storage plumbing
# --------------------------------------------------------------------------


def _gcloud_binary() -> str:
    resolved = shutil.which(settings.gcloud_path)
    if resolved is None:
        raise CloudBackupError(
            f"'{settings.gcloud_path}' was not found on this server's PATH. Install the Google Cloud SDK, or set "
            "THANOS_GCLOUD_PATH to its absolute path (a service manager's PATH is often narrower than your shell's)."
        )
    return resolved


async def run_gcloud(args: list[str], timeout: int | None = None) -> CommandResult:
    """Run one `gcloud storage` command.

    Callers pass the sub-command and its arguments only (e.g.
    `["ls", "-l", uri]`); this prepends `storage` and the global flags that
    every invocation needs. Never uses a shell, so no argument can be
    interpreted as anything but a single literal argv entry.
    """
    return await _run_gcloud_argv(["storage", *args], timeout=timeout, label=f"gcloud storage {' '.join(args)}")


async def gcloud_version() -> CommandResult:
    """`gcloud version` - the identity/liveness probe used by `check_access`.

    Deliberately not routed through `run_gcloud`: `version` is a top-level
    gcloud command, not a `storage` sub-command, so prepending the surface
    name would make it fail with an unhelpful "unknown command".
    """
    return await _run_gcloud_argv(["version"], timeout=90, label="gcloud version")


async def _run_gcloud_argv(args: list[str], *, timeout: int | None, label: str) -> CommandResult:
    """Launch gcloud with the global flags every Thanos invocation needs."""
    binary = _gcloud_binary()
    limit = timeout or settings.cloud_backup_timeout_seconds
    env = {
        **os.environ,
        # gcloud must never sit waiting on a y/n prompt inside a background
        # job with nobody attached to answer it.
        "CLOUDSDK_CORE_DISABLE_PROMPTS": "1",
    }
    # `--quiet` is the belt to that env var's braces (it also suppresses the
    # progress trackers, which are noise in a captured log). It is a *global*
    # gcloud flag, so it has to sit before the surface name.
    argv = [binary, "--quiet", *args]

    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
    except OSError as exc:
        raise CloudBackupError(f"Could not start {binary}: {exc}") from exc

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=limit)
    except asyncio.TimeoutError:
        # Leaving an orphaned transfer holding a half-written object is
        # worse than the timeout itself.
        try:
            proc.kill()
            await proc.wait()
        except ProcessLookupError:
            pass
        raise CloudBackupError(f"{label} timed out after {limit}s.") from None

    return CommandResult(
        ok=proc.returncode == 0,
        stdout=stdout_bytes.decode("utf-8", "replace"),
        stderr=stderr_bytes.decode("utf-8", "replace"),
        returncode=proc.returncode,
    )


def _fail(action: str, result: CommandResult) -> CloudBackupError:
    detail = (result.stderr or result.stdout or "").strip()
    if len(detail) > ERROR_TEXT_LIMIT:
        detail = detail[:ERROR_TEXT_LIMIT] + "…"
    hint = ""
    lowered = detail.lower()
    if "403" in detail or "access denied" in lowered or "permission" in lowered:
        hint = (
            " The account gcloud is authenticated as needs Storage Object Admin on this bucket "
            "(list + read + write + delete). Check with: gcloud auth list"
        )
    elif "404" in detail or "matched no objects" in lowered or "not found" in lowered:
        hint = " Check the bucket name and path are correct and the bucket exists."
    return CloudBackupError(f"{action} failed (exit {result.returncode}).{hint}\n{detail}".strip())


def object_uri(bucket_uri: str, name: str) -> str:
    return f"{normalize_uri(bucket_uri)}/{validate_object_name(name)}"


def validate_object_name(name: str) -> str:
    """Guard for every caller-supplied object name. Anything that isn't
    shaped exactly like an archive this module wrote is rejected outright -
    that closes off traversal (`../`), whole-prefix wildcards (`*`) and
    "delete some other team's object in the same bucket"."""
    candidate = (name or "").strip()
    if not OBJECT_NAME_RE.match(candidate):
        raise CloudBackupError(f"'{candidate}' is not a valid Thanos archive name.")
    return candidate


# --------------------------------------------------------------------------
# Building and inspecting archives
# --------------------------------------------------------------------------


def _archive_name(now: datetime | None = None) -> str:
    """`thanos-data-<UTC timestamp>-<random>.tar.gz`.

    The timestamp leads so a plain lexical sort of the bucket listing is
    also a chronological one. The random suffix exists because
    second-resolution timestamps collide in practice - a manual "Back up
    now" landing in the same second as a scheduled tick, or two servers
    pointed at the same bucket - and a collision would silently overwrite
    a backup with a different one rather than keeping both.
    """
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d-%H%M%SZ")
    return f"{ARCHIVE_PREFIX}{stamp}-{secrets.token_hex(2)}{ARCHIVE_SUFFIX}"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


async def build_archive(workdir: Path, trigger: str) -> tuple[Path, dict]:
    """Produce a self-describing .tar.gz of the whole dataset in `workdir`
    and return its path plus the manifest that went inside it."""
    workdir.mkdir(parents=True, exist_ok=True)
    db_copy = workdir / DB_MEMBER_NAME

    snapshot = await db_backup.snapshot_to(db_copy)
    if not snapshot.success:
        raise CloudBackupError(f"Could not snapshot the database: {snapshot.error}")
    if not db_copy.is_file():
        raise CloudBackupError("Database snapshot produced no file (is this a non-SQLite deployment?).")

    archive_path = workdir / _archive_name()

    def _build() -> tuple[Path, dict]:
        quarantine_files = sorted(p for p in settings.quarantine_dir.glob("*.json") if p.is_file())

        manifest = {
            "app": settings.app_name,
            "schema": 1,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "hostname": socket.gethostname(),
            "environment": settings.environment,
            "trigger": trigger,
            "db_filename": DB_MEMBER_NAME,
            "db_bytes": db_copy.stat().st_size,
            # Checked before the live database is replaced - see verify_archive.
            "db_sha256": _sha256(db_copy),
            "quarantine_files": [p.name for p in quarantine_files],
            "table_counts": _table_counts(db_copy),
        }
        manifest_path = workdir / MANIFEST_MEMBER_NAME
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        with tarfile.open(archive_path, "w:gz") as tar:
            tar.add(manifest_path, arcname=MANIFEST_MEMBER_NAME)
            tar.add(db_copy, arcname=DB_MEMBER_NAME)
            for extra in quarantine_files:
                tar.add(extra, arcname=f"{QUARANTINE_MEMBER_DIR}/{extra.name}")
        return archive_path, manifest

    # sha256 over the whole database plus gzip compression of it is
    # seconds of pure CPU on a real dataset. On the event loop that is
    # seconds during which nobody can load a page, every three hours.
    return await asyncio.to_thread(_build)


def _table_counts(db_path: Path) -> dict:
    """A few row counts stored alongside the archive purely so a human can
    tell at a glance whether a given backup is the one they want ("this is
    the one from before we cleared the team") without downloading and
    opening it. Best-effort: never fail a backup over a stats query."""
    wanted = ("users", "teams", "tasks", "apps", "notes", "recurring_tasks", "audit_log")
    counts: dict[str, int] = {}
    try:
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
            present = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in wanted:
                if table in present:
                    counts[table] = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])  # noqa: S608
    except sqlite3.Error as exc:
        log.warning("cloud_backup.table_counts_failed", error=str(exc))
    return counts


def extract_archive(archive_path: Path, dest_dir: Path) -> tuple[Path, dict]:
    """Unpack an archive and hand back the database file inside it plus its
    manifest, having proven the contents are intact.

    Everything here is a precondition for touching the live database, in
    the order that fails cheapest first:

    - `filter="data"` (Python 3.12+) refuses absolute paths, `..` escapes,
      symlinks, devices and setuid bits while unpacking. A backup archive
      is data from off-machine; treating it as trusted input is how a
      restore feature becomes an arbitrary-file-write.
    - the archive must actually contain a database member
    - the SHA-256 recorded at backup time must match the bytes we got, so a
      truncated or partially-uploaded download is caught here rather than
      by the app falling over an hour later
    - SQLite's own `PRAGMA integrity_check` must pass, and the file must
      look like a Thanos database (a `users` table), so pointing this at
      some other project's backup fails loudly instead of wiping everyone
      out and booting empty.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(archive_path, "r:gz") as tar:
            tar.extractall(dest_dir, filter="data")
    except (tarfile.TarError, OSError, ValueError) as exc:
        raise CloudBackupError(f"Archive could not be unpacked - it may be corrupted or incomplete ({exc}).") from exc

    manifest: dict = {}
    manifest_path = dest_dir / MANIFEST_MEMBER_NAME
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("cloud_backup.manifest_unreadable", error=str(exc))

    db_path = dest_dir / str(manifest.get("db_filename") or DB_MEMBER_NAME)
    if not db_path.is_file():
        raise CloudBackupError("Archive does not contain a Thanos database file.")

    expected_hash = manifest.get("db_sha256")
    if expected_hash:
        actual_hash = _sha256(db_path)
        if actual_hash != expected_hash:
            raise CloudBackupError(
                "Archive checksum does not match - the download is corrupt or incomplete. "
                "The live database has NOT been touched. Try again, or pick another backup."
            )

    _verify_sqlite(db_path)
    return db_path, manifest


def _verify_sqlite(db_path: Path) -> None:
    try:
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
            result = conn.execute("PRAGMA integrity_check").fetchone()
            if not result or result[0] != "ok":
                raise CloudBackupError(
                    f"Database inside the archive failed its integrity check: {result and result[0]}"
                )
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.Error as exc:
        raise CloudBackupError(f"Database inside the archive is not readable ({exc}).") from exc
    if "users" not in tables:
        raise CloudBackupError(
            "That archive does not look like a Thanos backup (no users table) - refusing to restore it."
        )


# --------------------------------------------------------------------------
# Bucket operations
# --------------------------------------------------------------------------


_LS_LINE_RE = re.compile(r"^\s*(?P<size>\d+)\s+(?P<updated>\S+)\s+(?P<uri>gs://\S+)\s*$")


def parse_ls_long(
    output: str,
    *,
    name_pattern: re.Pattern[str] | None = None,
    latest_name: str | None = None,
) -> list[RemoteObject]:
    """Parse `gcloud storage ls -l` output.

    Format is `<size> <RFC3339 timestamp> <url>` per object plus a trailing
    `TOTAL:` line. Anything that doesn't match that shape (warnings, blank
    lines, future noise from an SDK upgrade) is skipped rather than
    guessed at - a listing that silently drops an unparseable line is much
    better than one that invents a zero-byte backup.

    `name_pattern`/`latest_name` default to this module's full-database
    archives. `services/user_sync.py` passes its own so that per-user
    archives, which share the output format but not the naming scheme, can
    reuse the parser instead of copying it.
    """
    pattern = name_pattern or OBJECT_NAME_RE
    latest = latest_name or LATEST_NAME
    objects: list[RemoteObject] = []
    for line in output.splitlines():
        match = _LS_LINE_RE.match(line)
        if not match:
            continue
        uri = match.group("uri")
        name = uri.rsplit("/", 1)[-1]
        if not pattern.match(name):
            continue
        objects.append(
            RemoteObject(
                name=name,
                size_bytes=int(match.group("size")),
                updated_at=match.group("updated"),
                uri=uri,
                is_latest=name == latest,
            )
        )
    # The fixed "latest" pointer is pinned to the top since it's the one an
    # admin reaches for by default; the rest are newest-first. Sorting by
    # *name* rather than the reported timestamp is deliberate - the name
    # embeds the UTC instant the snapshot was taken, whereas the object
    # timestamp is when it finished uploading, and a re-upload (or the
    # server-side copy that refreshes the pointer) can reorder those.
    timestamped = sorted((o for o in objects if not o.is_latest), key=lambda o: o.name, reverse=True)
    latest = [o for o in objects if o.is_latest]
    return latest + timestamped


async def list_objects(bucket_uri: str) -> list[RemoteObject]:
    base = normalize_uri(bucket_uri)
    result = await run_gcloud(["ls", "-l", f"{base}/{ARCHIVE_PREFIX}*{ARCHIVE_SUFFIX}"], timeout=120)
    if not result.ok:
        combined = f"{result.stderr}{result.stdout}".lower()
        # An empty prefix is a completely normal state (nothing backed up
        # yet), but gcloud reports it as a hard error ("One or more URLs
        # matched no objects"). Both spellings are matched because the
        # wording differs across SDK versions, so a mixed-version SDK on an
        # older box still reads as "empty" rather than "broken".
        if "matched no objects" in combined or "no urls matched" in combined:
            return []
        raise _fail("Listing the bucket", result)
    return parse_ls_long(result.stdout)


async def check_access(bucket_uri: str) -> dict:
    """End-to-end proof that the credentials this process has can do all
    four things a backup needs - list, write, read back, delete - by
    actually doing them with a throwaway probe object.

    A plain `ls` is not enough: read-only access lists happily and then
    fails three hours later inside a cron job that nobody is watching.
    Better to find out from a button labelled "Test bucket access".
    """
    base = normalize_uri(bucket_uri)
    checks: list[dict] = []

    def record(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})

    binary = _gcloud_binary()
    record("gcloud available", True, binary)

    identity = await gcloud_version()
    record(
        "gcloud storage runs",
        identity.ok,
        (identity.stdout.splitlines() or [""])[0].strip() if identity.ok else identity.stderr.strip()[:300],
    )
    if not identity.ok:
        return {"ok": False, "bucket_uri": base, "checks": checks}

    listing = await run_gcloud(["ls", "-l", f"{base}/{ARCHIVE_PREFIX}*{ARCHIVE_SUFFIX}"], timeout=120)
    listed_ok = listing.ok or "matched no objects" in f"{listing.stderr}{listing.stdout}".lower()
    count = len(parse_ls_long(listing.stdout)) if listing.ok else 0
    record("list objects", listed_ok, f"{count} archive(s) found" if listed_ok else listing.stderr.strip()[:300])

    probe_name = f"{ARCHIVE_PREFIX}accesscheck-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}{ARCHIVE_SUFFIX}"
    probe_uri = f"{base}/{probe_name}"
    write_ok = read_ok = delete_ok = False
    with tempfile.TemporaryDirectory(prefix="thanos-probe-") as tmp:
        local = Path(tmp) / probe_name
        with tarfile.open(local, "w:gz") as tar:
            marker = Path(tmp) / MANIFEST_MEMBER_NAME
            marker.write_text(
                json.dumps({"probe": True, "at": datetime.now(timezone.utc).isoformat()}), encoding="utf-8"
            )
            tar.add(marker, arcname=MANIFEST_MEMBER_NAME)

        upload = await run_gcloud(["cp", str(local), probe_uri], timeout=180)
        write_ok = upload.ok
        record("write objects", write_ok, "" if write_ok else upload.stderr.strip()[:300])

        if write_ok:
            back = Path(tmp) / "roundtrip.tar.gz"
            download = await run_gcloud(["cp", probe_uri, str(back)], timeout=180)
            read_ok = download.ok and back.is_file() and back.stat().st_size > 0
            record("read objects", read_ok, "" if read_ok else download.stderr.strip()[:300])

            removal = await run_gcloud(["rm", probe_uri], timeout=180)
            delete_ok = removal.ok
            record(
                "delete objects",
                delete_ok,
                "" if delete_ok else f"probe object {probe_name} may be left behind: {removal.stderr.strip()[:300]}",
            )

    ok = all(check["ok"] for check in checks)
    return {"ok": ok, "bucket_uri": base, "checks": checks}


async def _guard_first_push(state: CloudBackupState, base: str) -> None:
    """Refuse the very first push into a folder that already contains
    somebody else's archives.

    The scenario this exists for is specific and entirely plausible: two
    people run their own local copies of Thanos and both paste the same
    `gs://.../thanos-data` URI into the bucket setting, because that is the
    path written down in the runbook. Without this check the second person's
    first push lands in the same folder, the shared `latest` pointer starts
    flip-flopping between two unrelated datasets, and pruning quietly deletes
    the other person's archives. The failure is silent until someone tries to
    restore and gets a stranger's database.

    A folder this deployment has already pushed to or pulled from is its own,
    so the check applies only until ownership is established. It is scoped to
    local mode: a server deployment is a single shared instance by definition,
    and adding a new way for its scheduled backup to start failing would be a
    regression, not a safeguard.
    """
    if not features.is_local():
        return
    if state.claimed_uri and normalize_uri(state.claimed_uri) == base:
        return

    existing = await list_objects(base)
    if not existing:
        return

    # Scoped to Thanos archives specifically: those are the objects a push
    # would add to, prune from, and re-point `latest` at. Unrelated files
    # sharing the prefix are none of our business, and refusing to start
    # because of them would just be obstructive.
    raise CloudBackupError(
        f"{base} already contains {len(existing)} Thanos backup object(s), and this copy "
        "has never pushed to or pulled from it. Refusing to write into a folder that may "
        "belong to someone else. Either point at a folder of your own (for example "
        f"{base}/<your-name>), or, if these really are your backups, restore from this "
        "folder once to adopt it - after that pushes proceed normally."
    )


async def push(db: AsyncSession, actor: str, trigger: str = "manual") -> PushResult:
    """Build an archive and upload it, then refresh the fixed `latest`
    pointer and prune old archives. Records the outcome (success *or*
    failure) on the state row either way, because "the backup job has been
    quietly failing for two weeks" is the failure mode that actually loses
    data."""
    state = await get_state(db)
    base = normalize_uri(state.bucket_uri)
    await _guard_first_push(state, base)
    started = datetime.now(timezone.utc)
    state.last_run_at = started.replace(tzinfo=None)

    async with _operation_lock:
        try:
            with tempfile.TemporaryDirectory(prefix="thanos-cloud-backup-") as tmp:
                archive_path, _manifest = await build_archive(Path(tmp), trigger)
                size = archive_path.stat().st_size
                name = archive_path.name

                upload = await run_gcloud(["cp", str(archive_path), f"{base}/{name}"])
                if not upload.ok:
                    raise _fail("Upload", upload)

                # Server-side copy: no second upload of the same bytes.
                pointer = await run_gcloud(["cp", f"{base}/{name}", f"{base}/{LATEST_NAME}"])
                if not pointer.ok:
                    # The real archive is safely uploaded; a stale pointer
                    # is a nuisance, not data loss, so don't fail the run.
                    log.warning("cloud_backup.latest_pointer_failed", error=pointer.stderr.strip()[:300])

            pruned = await _prune(base, state.keep)
        except CloudBackupError as exc:
            state.last_error = str(exc)[:ERROR_TEXT_LIMIT]
            await db.commit()
            log.error("cloud_backup.push_failed", error=str(exc), trigger=trigger)
            raise
        except Exception as exc:  # noqa: BLE001 - never let a backup crash a scheduler tick
            state.last_error = f"Unexpected error: {exc}"[:ERROR_TEXT_LIMIT]
            await db.commit()
            log.exception("cloud_backup.push_crashed", trigger=trigger)
            raise CloudBackupError(state.last_error) from exc

    duration_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
    state.last_success_at = datetime.now(timezone.utc).replace(tzinfo=None)
    state.last_error = ""
    state.last_object = name
    state.last_size_bytes = size
    state.last_duration_ms = duration_ms
    # This deployment now owns the destination, so subsequent pushes skip the
    # "is the folder empty" check (it obviously isn't - we just filled it).
    state.claimed_uri = base
    await db.commit()

    log.info("cloud_backup.pushed", object=name, size_bytes=size, duration_ms=duration_ms, trigger=trigger, actor=actor)
    return PushResult(object_name=name, size_bytes=size, duration_ms=duration_ms, pruned=pruned)


async def _prune(base: str, keep: int) -> list[str]:
    """Delete all but the `keep` newest timestamped archives. The `latest`
    pointer is never a prune candidate. Failures here are logged and
    swallowed: a bucket that's one object over budget is not a reason to
    report a successful backup as failed."""
    try:
        objects = await list_objects(base)
    except CloudBackupError as exc:
        log.warning("cloud_backup.prune_list_failed", error=str(exc))
        return []

    stale = [o for o in objects if not o.is_latest][max(0, keep) :]
    removed: list[str] = []
    for obj in stale:
        result = await run_gcloud(["rm", obj.uri], timeout=180)
        if result.ok:
            removed.append(obj.name)
        else:
            log.warning("cloud_backup.prune_failed", object=obj.name, error=result.stderr.strip()[:300])
    if removed:
        log.info("cloud_backup.pruned", count=len(removed))
    return removed


async def delete_object(bucket_uri: str, name: str) -> None:
    uri = object_uri(bucket_uri, name)
    async with _operation_lock:
        result = await run_gcloud(["rm", uri], timeout=180)
    if not result.ok:
        combined = f"{result.stderr}{result.stdout}".lower()
        if "matched no objects" in combined or "no urls matched" in combined:
            raise CloudBackupError(f"'{name}' no longer exists in the bucket.")
        raise _fail("Delete", result)
    log.info("cloud_backup.deleted", object=name)


async def download_object(bucket_uri: str, name: str, dest: Path) -> Path:
    uri = object_uri(bucket_uri, name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    result = await run_gcloud(["cp", uri, str(dest)])
    if not result.ok:
        raise _fail("Download", result)
    if not dest.is_file() or dest.stat().st_size == 0:
        raise CloudBackupError(f"Downloaded '{name}' but the file is empty.")
    return dest


async def pull_and_restore(bucket_uri: str, name: str) -> PullResult:
    """Download an archive, verify it end to end, and make its database the
    live one.

    The ordering matters and is the whole point of this function: nothing
    touches the live database until the archive has been downloaded,
    unpacked, checksum-matched and integrity-checked. If any of that fails,
    the running system is exactly as it was.

    The verified database is first written into the local backups directory
    under a normal snapshot name, so what came out of the bucket is
    *itself* a restorable local snapshot afterwards, and then swapped in via
    the same code path as an ordinary local restore (which takes its own
    pre-restore safety snapshot first, so this is undoable).
    """
    base = normalize_uri(bucket_uri)
    validated = validate_object_name(name)

    async with _operation_lock:
        with tempfile.TemporaryDirectory(prefix="thanos-cloud-restore-") as tmp:
            tmp_path = Path(tmp)
            archive = await download_object(base, validated, tmp_path / validated)
            size = archive.stat().st_size
            # Decompression + integrity_check is CPU-bound; keep it off the loop.
            db_path, manifest = await asyncio.to_thread(extract_archive, archive, tmp_path / "unpacked")

            local_copy = db_backup.new_snapshot_path()
            local_copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(db_path, local_copy)

            restored = await db_backup.restore_from_file(local_copy)
            if not restored.success:
                raise CloudBackupError(restored.error or "Restore failed.")

            _restore_quarantine_files(tmp_path / "unpacked")

    await _reclaim_after_restore(base)

    log.info("cloud_backup.restored", object=validated, size_bytes=size)
    return PullResult(object_name=validated, size_bytes=size, manifest=manifest, local_snapshot=local_copy.name)


async def _reclaim_after_restore(base: str) -> None:
    """Re-point the restored settings row at the bucket we actually pulled
    from, and in local mode switch scheduled pushes back off.

    A restore replaces every row in the database, including the cloud-backup
    settings - which arrive carrying whatever the *source* deployment was
    configured with. On a personal copy that is a real hazard: pull the
    team's server archive to inspect it, and the row that lands says
    "enabled: true, bucket: <the shared team folder>", so within the hour a
    laptop starts pushing its own data over the team's backups on a schedule
    nobody set up. Scheduled pushes therefore stay off until the owner turns
    them on deliberately.

    Claiming the URI is the other half: having pulled from this folder, this
    deployment is now demonstrably entitled to write to it, so the
    first-push emptiness check must not block it afterwards.
    """
    try:
        # Resolved through the module, not bound at import: the test suite
        # re-points app.database at an isolated file, and a captured
        # reference here would quietly write to the wrong database.
        async with db_module.SessionLocal() as db:
            state = await get_state(db)
            state.bucket_uri = base
            state.claimed_uri = base
            if features.is_local():
                state.enabled = False
            await db.commit()
    except Exception:  # noqa: BLE001 - the restore itself already succeeded
        # Never turn a successful restore into a failure over bookkeeping.
        # The worst case is an admin re-entering the bucket URI by hand.
        log.exception("cloud_backup.reclaim_after_restore_failed", bucket_uri=base)


def _restore_quarantine_files(unpacked_dir: Path) -> None:
    """Put back the recoverable per-team/per-user exports that shipped in
    the archive. Copied rather than moved-over-the-top: an existing file
    with the same name is left alone, since on a rebuild these are the only
    copy of data that was deliberately taken out of the database."""
    source_dir = unpacked_dir / QUARANTINE_MEMBER_DIR
    if not source_dir.is_dir():
        return
    settings.quarantine_dir.mkdir(parents=True, exist_ok=True)
    for item in source_dir.glob("*.json"):
        target = settings.quarantine_dir / item.name
        if not target.exists():
            try:
                shutil.copy2(item, target)
            except OSError as exc:
                log.warning("cloud_backup.quarantine_restore_failed", file=item.name, error=str(exc))


async def latest_object_name(bucket_uri: str) -> str:
    """Name of the archive "restore the latest" should use. Prefers the
    fixed pointer object, falling back to the newest timestamped archive if
    a previous run managed to upload but not update the pointer."""
    objects = await list_objects(bucket_uri)
    if not objects:
        raise CloudBackupError("There are no backups in the bucket yet.")
    return objects[0].name
