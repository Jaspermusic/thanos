"""Background scheduled jobs via APScheduler - runs inside the same process
as the API for simplicity. For heavier workloads, swap the executor for a
distributed one (Celery/RQ + Redis) without changing job logic much.
"""

from __future__ import annotations

import asyncio
import re
import shutil
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import structlog
from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import delete, select
from sqlalchemy.orm import selectinload

from app import database as db_module
from app import features
from app.config import settings
from app.models.audit import AuditLog
from app.models.git import GitCredential, GitRepo, RepoScript, RepoScriptSchedule
from app.models.recurring import RecurringTask
from app.models.script import ExecutionLog
from app.models.task import Task
from app.models.user import User
from app.models.user_sync import UserSyncState
from app.services import app_settings, cloud_backup, user_sync
from app.services.db_backup import run_backup
from app.services.recurrence_engine import generate_occurrences
from app.services.snow_sync import sync_freeze_calendar
from app.timezones import get_timezone_zone

log = structlog.get_logger()
scheduler = AsyncIOScheduler()
REPO_SCHEDULE_JOB_PREFIX = "repo_schedule:"


async def compute_daily_digest() -> dict:
    """Summarize what's due today + overdue, across one-off tasks and
    recurring occurrences. Currently logs a structured summary; wire this
    into Slack/Teams/email in the next iteration (see README roadmap).
    """
    today = date.today()
    async with db_module.SessionLocal() as db:
        result = await db.execute(select(Task).where(Task.due_date.is_not(None), Task.status != "done"))
        tasks = result.scalars().all()
        overdue = [t for t in tasks if t.due_date < today]
        due_today = [t for t in tasks if t.due_date == today]

        # rules/overrides must be eager-loaded: generate_occurrences touches
        # both, and a lazy load from this async job raises MissingGreenlet.
        result = await db.execute(
            select(RecurringTask).options(selectinload(RecurringTask.rules), selectinload(RecurringTask.overrides))
        )
        recurring_due_today = []
        for rt in result.scalars().all():
            for occ in generate_occurrences(rt, today, today):
                # `generate_occurrences` emits skipped occurrences so the
                # calendar can strike them through; a skipped slot is
                # explicitly not work due today, so it must not be counted.
                if occ.status != "done" and not occ.skipped:
                    recurring_due_today.append(occ.title)

        summary = {
            "date": today.isoformat(),
            "overdue_count": len(overdue),
            "due_today_count": len(due_today) + len(recurring_due_today),
        }
        log.info("daily_digest", **summary)
        return summary


async def cleanup_old_logs(days: int = 30) -> None:
    """House-keeping: remove plain-text run log files older than N days.
    ExecutionLog rows in the DB are kept indefinitely for audit purposes;
    this only prunes the redundant on-disk copies."""
    cutoff = date.today() - timedelta(days=days)

    def _sweep() -> int:
        removed = 0
        for f in settings.logs_dir.glob("*.log"):
            # Only delete files that match the run-log naming scheme
            # produced by script_runner._persist_log:
            #   {task_ref}_{script_name}_{unix_timestamp}.log
            # The trailing `_{digits}.log` distinguishes these from
            # application logs that live in the same directory (app.log,
            # thanos.log, rotation suffixes like thanos.log.1, etc.) and
            # must never be unlinked out from under the running server.
            if not _is_run_log(f.name):
                continue
            try:
                if date.fromtimestamp(f.stat().st_mtime) < cutoff:
                    f.unlink()
                    removed += 1
            except OSError:
                continue
        return removed

    # Stat-ing and unlinking thousands of files is blocking work; on the
    # event loop it would freeze every request for the duration.
    removed = await asyncio.to_thread(_sweep)
    if removed:
        log.info("logs_cleanup", removed=removed)


# Matches the `_{unix_timestamp}.log` suffix that script_runner appends to
# every run log. Unix timestamps at this epoch are 10 digits; this pattern
# accepts 9-11 to be safe across the century without matching short names
# like `app.log` or rotation suffixes like `thanos.log.1`.
_RUN_LOG_SUFFIX_RE = re.compile(r"_\d{9,11}\.log$")


def _is_run_log(filename: str) -> bool:
    """True only for filenames that look like script_runner produced them."""
    return bool(_RUN_LOG_SUFFIX_RE.search(filename))


# ---------------------------------------------------------------------------
# Retention jobs — bounded-batch deletes so a first run against a huge
# backlog cannot hold SQLite's single write lock long enough to stall
# every other request.
# ---------------------------------------------------------------------------

# 5 000 rows per DELETE keeps each write transaction well under 100 ms on
# typical hardware. Small enough to avoid starving concurrent readers,
# large enough to make meaningful progress per iteration.
_RETENTION_BATCH_SIZE = 5_000


async def _purge_older_than(model, timestamp_column, cutoff: datetime, event: str, extra_filters=()) -> int:
    """Delete rows older than `cutoff`, a bounded batch at a time.

    Expressed with ORM constructs rather than raw SQL for one specific
    reason: the cutoff then goes through SQLAlchemy's DateTime bind
    processor, which renders it in exactly the format the rows were written
    in. Handing a `datetime` straight to a `text()` statement instead
    relies on sqlite3's default datetime adapter - deprecated since Python
    3.12, and it appends a '+00:00' offset that the stored values don't
    have, leaving the comparison to lexicographic luck at the boundary.
    """
    total_deleted = 0
    async with db_module.SessionLocal() as db:
        while True:
            doomed_query = (
                select(model.id).where(timestamp_column < cutoff, *extra_filters).limit(_RETENTION_BATCH_SIZE)
            )
            doomed_ids = (await db.execute(doomed_query)).scalars().all()
            if not doomed_ids:
                break
            # Delete by the exact id list we just fetched, and count progress
            # from that list's length rather than `result.rowcount` - some
            # driver/dialect combinations don't reliably report the affected
            # row count for a subquery-driven DELETE, which could otherwise
            # make this loop stop early and leave old rows undeleted forever.
            await db.execute(delete(model).where(model.id.in_(doomed_ids)))
            await db.commit()
            total_deleted += len(doomed_ids)
            if len(doomed_ids) < _RETENTION_BATCH_SIZE:
                break
    if total_deleted:
        log.info(event, deleted=total_deleted, cutoff=cutoff.isoformat())
    return total_deleted


async def purge_old_audit_logs() -> int:
    """Delete audit_log rows older than the configured retention window."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=app_settings.current().audit_retention_days)
    return await _purge_older_than(AuditLog, AuditLog.timestamp, cutoff, "retention.audit_log")


async def purge_old_execution_logs() -> int:
    """Delete execution_logs rows for *built-in* scripts older than the
    configured retention window.

    These rows carry the full stdout/stderr of every run in a TEXT column,
    so this is the table most likely to dominate the database file if left
    unbounded - hence a much shorter default window than the audit log's.

    Restricted to repo_script_id IS NULL so runner logs are handled
    exclusively by `purge_old_repo_run_logs` on its own (shorter) cadence.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=app_settings.current().execution_log_retention_days)
    return await _purge_older_than(
        ExecutionLog,
        ExecutionLog.started_at,
        cutoff,
        "retention.execution_logs",
        extra_filters=(ExecutionLog.repo_script_id.is_(None),),
    )


async def purge_old_repo_run_logs() -> int:
    """Delete execution_logs rows for *runner* scripts older than the
    configured retention window.

    Separate from built-in script retention because runner logs are
    typically high-volume throwaway output (CI-style), and operators want a
    shorter default (7 days vs 90) without losing 90 days of built-in
    script history.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=app_settings.current().repo_run_log_retention_days)
    return await _purge_older_than(
        ExecutionLog,
        ExecutionLog.started_at,
        cutoff,
        "retention.repo_run_logs",
        # `finished_at IS NULL` marks a run that is still executing. Its row
        # exists from the moment the run starts, so a long-running job can be
        # older than the retention window while still going; deleting it would
        # orphan the run and its result would be written to nothing.
        extra_filters=(
            ExecutionLog.repo_script_id.isnot(None),
            ExecutionLog.finished_at.isnot(None),
        ),
    )


#: Grace period before an artifact directory with no matching row is
#: considered orphaned. A run's `execution_logs` row is created *before* its
#: artifacts are ever written, so a directory without a row is genuinely
#: unreachable - but the grace period keeps this job harmless even if that
#: ordering is ever changed by a future edit.
_ARTIFACT_ORPHAN_GRACE = timedelta(hours=1)


async def purge_orphan_run_artifacts() -> int:
    """Delete artifact directories whose `execution_logs` row is gone.

    Artifacts are stored outside the sandbox root (so they outlive the run)
    and are therefore missed by both `purge_stale_sandboxes` (age-based, and
    a different root) and `purge_old_repo_run_logs` (rows only). Without this
    job every artifact ever produced stays on disk forever, and the ones
    whose history row has been purged are not even reachable from the UI.
    """
    from app.services.repo_runner import artifacts_root

    root = artifacts_root()
    if not root.is_dir():
        return 0

    async with db_module.SessionLocal() as db:
        result = await db.execute(select(ExecutionLog.id).where(ExecutionLog.repo_script_id.isnot(None)))
        live_jobs = set(result.scalars().all())

    removed = await asyncio.to_thread(_remove_orphan_artifact_dirs, root, live_jobs)
    if removed:
        log.info("scheduler.run_artifacts_purged", count=removed)
    return removed


def _remove_orphan_artifact_dirs(root: Path, live_jobs: set[int]) -> int:
    """Blocking half of `purge_orphan_run_artifacts`, run in a thread because
    it is filesystem I/O that would otherwise stall the event loop."""
    cutoff = datetime.now(timezone.utc) - _ARTIFACT_ORPHAN_GRACE
    removed = 0
    for entry in root.iterdir():
        if not entry.is_dir() or entry.is_symlink():
            continue
        try:
            job_number = int(entry.name)
        except ValueError:
            # Not a job directory; leave anything we don't recognise alone
            # rather than deleting a path someone else put here.
            continue
        if job_number in live_jobs:
            continue
        try:
            mtime = datetime.fromtimestamp(entry.stat().st_mtime, tz=timezone.utc)
        except OSError:
            continue
        if mtime > cutoff:
            continue
        try:
            shutil.rmtree(entry)
            removed += 1
        except OSError as exc:
            log.warning("scheduler.artifact_purge_failed", path=str(entry), error=str(exc))
    return removed


async def purge_stale_sandboxes_job() -> None:
    """Sweep up run sandboxes that outlived their run.

    Cleanup normally happens inline in a `finally`, so this only ever finds
    anything after a hard kill (OOM killer, `kill -9`, power loss) skipped
    that. Without it those working copies sit on disk forever. Runs in a
    thread because it is filesystem I/O, which would otherwise block the
    event loop for as long as the walk takes.
    """
    from app.services.repo_runner import purge_stale_sandboxes

    removed = await asyncio.to_thread(purge_stale_sandboxes)
    if removed:
        log.info("scheduler.sandboxes_purged", count=removed)


async def sync_freeze_calendar_job() -> None:
    """Daily pull of the ServiceNow change-freeze calendar (see
    services/snow_sync.py). Also runs once at app startup (main.py) so the
    calendar isn't empty on a fresh boot.

    Re-checks the feature switch at run time as well as at scheduling time:
    the job is unregistered when Freezes is turned off, but a tick that was
    already in flight when that happened would otherwise still dial out to
    ServiceNow after the operator believed they had stopped it."""
    if not features.is_enabled(features.Feature.freezes):
        log.info("freeze_sync.skipped_disabled")
        return
    # sync_freeze_calendar records its own failures in the status row and
    # does not raise, but an error reaching *this* far (a database problem,
    # say) would otherwise propagate into APScheduler and, depending on the
    # job's error handling, could stop the schedule entirely. A background
    # job must never take the scheduler down with it.
    try:
        async with db_module.SessionLocal() as db:
            status = await sync_freeze_calendar(db)
            log.info(
                "freeze_sync.scheduled_run",
                success=status.success,
                windows_count=status.windows_count,
            )
    except Exception:
        log.exception("freeze_sync.job_failed")


async def db_backup_job() -> None:
    """Daily SQLite snapshot - see services/db_backup.py for the full
    rationale (single-file DB, VACUUM INTO for a consistent live copy)."""
    result = await run_backup()
    log.info("db_backup.scheduled_run", success=result.success, path=result.path)


CLOUD_BACKUP_JOB_ID = "cloud_backup"


async def cloud_backup_job() -> None:
    """Push the whole dataset off-site to the configured GCS bucket (every
    3 hours by default). Local snapshots die with the machine; this is the
    copy that survives it - see services/cloud_backup.py.

    Reads its own enabled flag at run time rather than relying on the job
    only being registered while enabled, so a race between an admin
    toggling the setting and a tick firing can't produce an unwanted
    upload. Failures are swallowed after being recorded on the state row
    (which the Admin page surfaces) - a backup that can't reach the bucket
    must never take the scheduler thread down with it.
    """
    async with db_module.SessionLocal() as db:
        state = await cloud_backup.get_state(db)
        if not state.enabled or not state.bucket_uri.strip():
            return
        try:
            result = await cloud_backup.push(db, actor="scheduler", trigger="scheduled")
            log.info(
                "cloud_backup.scheduled_run", success=True, object=result.object_name, size_bytes=result.size_bytes
            )
        except cloud_backup.CloudBackupError as exc:
            log.error("cloud_backup.scheduled_run", success=False, error=str(exc))
        except Exception as exc:  # noqa: BLE001 - defensive: a scheduler job must never raise
            log.exception("cloud_backup.scheduled_run_crashed", error=str(exc))


async def user_sync_job() -> None:
    """Push a personal copy for every user who asked for one.

    Runs on the same 3-hourly rhythm as the deployment backup, but is a
    completely separate concern: this writes one archive *per user*, to
    whichever bucket that user chose, so somebody who works on a laptop and
    a shared server keeps both in step without remembering to press a
    button.

    Users are pushed one at a time rather than concurrently - each push
    shells out to gcloud, and a burst of parallel uploads on a small box is
    exactly the kind of thing that makes the rest of the app feel slow. A
    failure is recorded on that user's row and the sweep moves on: one
    person's bad bucket URI must not stop everybody else's backup.
    """
    async with db_module.SessionLocal() as db:
        user_ids = (
            (await db.execute(select(UserSyncState.user_id).where(UserSyncState.auto_push.is_(True)))).scalars().all()
        )

    pushed = 0
    for user_id in user_ids:
        async with db_module.SessionLocal() as db:
            user = await db.get(User, user_id)
            # Deactivated or deleted accounts are skipped rather than
            # cleaned up here - this job's business is uploads, not user
            # lifecycle.
            if user is None or not user.is_active:
                continue
            try:
                with tempfile.TemporaryDirectory(prefix="thanos-user-sync-") as tmp:
                    await user_sync.push(db, user, Path(tmp))
                pushed += 1
            except (user_sync.UserSyncError, cloud_backup.CloudBackupError) as exc:
                log.warning("user_sync.scheduled_run_failed", user=user.username, error=str(exc))
            except Exception as exc:  # noqa: BLE001 - a scheduler job must never raise
                log.exception("user_sync.scheduled_run_crashed", user=user.username, error=str(exc))

    if user_ids:
        log.info("user_sync.scheduled_run", requested=len(user_ids), pushed=pushed)


async def sync_cloud_backup_job() -> None:
    """(Re)register the off-site backup job from the current settings.
    Called at startup and again whenever an admin changes the cadence or
    switches the job on/off, so changes apply without a restart."""
    async with db_module.SessionLocal() as db:
        state = await cloud_backup.get_state(db)
        enabled = state.enabled and bool(state.bucket_uri.strip())
        interval_hours = max(
            cloud_backup.MIN_INTERVAL_HOURS, min(cloud_backup.MAX_INTERVAL_HOURS, state.interval_hours)
        )

    if scheduler.get_job(CLOUD_BACKUP_JOB_ID) is not None:
        scheduler.remove_job(CLOUD_BACKUP_JOB_ID)
    if not enabled:
        log.info("cloud_backup.job_disabled")
        return

    scheduler.add_job(
        cloud_backup_job,
        "interval",
        hours=interval_hours,
        id=CLOUD_BACKUP_JOB_ID,
        replace_existing=True,
        # If the process was down when a tick was due, run once on the way
        # back up rather than skipping that window entirely - but coalesce
        # so a long outage triggers one catch-up backup, not twenty.
        coalesce=True,
        misfire_grace_time=3600,
        max_instances=1,
    )
    log.info("cloud_backup.job_scheduled", interval_hours=interval_hours)


# Applied to every scheduled job. Without these, APScheduler defaults to
# max_instances=1 but silently *drops* misfires, and a job that overruns
# logs a confusing "maximum number of running instances reached" error.
# Being explicit keeps behaviour stable across APScheduler upgrades.
_JOB_DEFAULTS = {
    "max_instances": 1,
    "coalesce": True,
    "misfire_grace_time": 3600,
}


# ---------------------------------------------------------------------------
# Repo-script schedules — the only schedule system left; the built-in
# Script Registry (and its cron schedules) was decommissioned in favour of
# Runner, whose ExecutionLog rows still exist and are purged above, but
# there is nothing left to schedule for it.
# above for runner-backed (git) scripts.
# ---------------------------------------------------------------------------


def repo_schedule_job_id(schedule_id: int) -> str:
    return f"{REPO_SCHEDULE_JOB_PREFIX}{schedule_id}"


def remove_repo_schedule_job(schedule_id: int) -> None:
    job_id = repo_schedule_job_id(schedule_id)
    if scheduler.get_job(job_id) is not None:
        scheduler.remove_job(job_id)


async def _run_repo_schedule(schedule_id: int) -> None:
    """Fire a single scheduled run of a repo-backed script.

    Mirrors `_run_script_schedule` but resolves a PAT the same way the
    HTTP endpoint does (per-user GitCredential, decrypted at fire time)
    and passes `run_as_user_id` through to the runner so secrets are
    scoped to the schedule's creator.
    """
    import shlex

    from app.services import repo_run_service, secrets
    from app.services.repo_runner import repo_host

    async with db_module.SessionLocal() as db:
        result = await db.execute(select(RepoScriptSchedule).where(RepoScriptSchedule.id == schedule_id))
        schedule = result.scalar_one_or_none()
        if schedule is None:
            log.warning("repo_schedule.missing", schedule_id=schedule_id)
            remove_repo_schedule_job(schedule_id)
            return
        if not schedule.enabled:
            log.info("repo_schedule.disabled_skip", schedule_id=schedule_id)
            remove_repo_schedule_job(schedule_id)
            return

        script = await db.get(RepoScript, schedule.repo_script_id)
        if script is None:
            log.warning(
                "repo_schedule.script_missing",
                schedule_id=schedule_id,
                repo_script_id=schedule.repo_script_id,
            )
            return
        if not script.is_enabled:
            log.info(
                "repo_schedule.script_disabled",
                schedule_id=schedule_id,
                script_name=script.name,
            )
            return

        repo = await db.get(GitRepo, script.repo_id)
        if repo is None:
            log.warning(
                "repo_schedule.repo_missing",
                schedule_id=schedule_id,
                repo_id=script.repo_id,
            )
            return

        # Resolve the creator's PAT exactly like the HTTP run endpoint:
        # look up the GitCredential for (user_id, host), decrypt it, and
        # proceed without a token if it is missing or undecryptable (public
        # repos work fine without one).
        token: str | None = None
        if schedule.user_id is not None:
            host = repo_host(repo.url)
            cred_result = await db.execute(
                select(GitCredential).where(
                    GitCredential.user_id == schedule.user_id,
                    GitCredential.host == host,
                )
            )
            credential = cred_result.scalar_one_or_none()
            if credential is not None:
                token = secrets.decrypt(credential.encrypted_token)
                if token is None:
                    log.warning(
                        "repo_schedule.token_undecryptable",
                        schedule_id=schedule_id,
                        host=host,
                    )

        extra_args: list[str] = []
        if schedule.args:
            try:
                extra_args = shlex.split(schedule.args)
            except ValueError as exc:
                # Validated on save, but a row written before that
                # validator existed - or edited directly - would otherwise
                # raise here and the schedule would look like a cron that
                # simply never fires, with the reason buried in a traceback.
                log.warning(
                    "repo_schedule.bad_args",
                    schedule_id=schedule_id,
                    args=schedule.args,
                    error=str(exc),
                )
                return

        schedule.last_triggered_at = datetime.now(timezone.utc)
        await db.commit()

        run_id, job_number = await repo_run_service.execute_repo_script(
            script=script,
            repo=repo,
            token=token,
            triggered_by=f"cron:{schedule.id}",
            task_ref=f"repo_schedule:{schedule.id}",
            extra_args=extra_args,
            run_as_user_id=schedule.user_id,
        )
        log.info(
            "repo_schedule.run_started",
            schedule_id=schedule.id,
            script_name=script.name,
            run_id=run_id,
            job_number=job_number,
        )


async def sync_repo_schedule_job(schedule_id: int) -> None:
    async with db_module.SessionLocal() as db:
        result = await db.execute(select(RepoScriptSchedule).where(RepoScriptSchedule.id == schedule_id))
        schedule = result.scalar_one_or_none()
        if schedule is None or not schedule.enabled:
            remove_repo_schedule_job(schedule_id)
            return

        trigger = CronTrigger.from_crontab(
            schedule.cron_expression,
            timezone=ZoneInfo(get_timezone_zone(schedule.timezone)),
        )
        scheduler.add_job(
            _run_repo_schedule,
            trigger,
            args=[schedule_id],
            id=repo_schedule_job_id(schedule_id),
            replace_existing=True,
            **_JOB_DEFAULTS,
        )


async def load_repo_schedule_jobs() -> None:
    for job in scheduler.get_jobs():
        if job.id.startswith(REPO_SCHEDULE_JOB_PREFIX):
            scheduler.remove_job(job.id)

    async with db_module.SessionLocal() as db:
        result = await db.execute(select(RepoScriptSchedule.id).where(RepoScriptSchedule.enabled.is_(True)))
        for schedule_id in result.scalars().all():
            await sync_repo_schedule_job(schedule_id)


async def _register_jobs() -> None:
    """(Re)create every scheduled job from the current runtime settings.

    Split out of `start_scheduler` so that saving a settings change can
    rebuild the schedule in place - APScheduler has no way to retune an
    existing trigger, so a changed cron hour means replacing the job.
    `replace_existing=True` makes that idempotent, and jobs belonging to a
    disabled feature are removed rather than skipped, so turning a feature
    off actually unschedules it instead of leaving the old job running
    until the next restart.
    """
    cfg = app_settings.current()

    scheduler.add_job(
        compute_daily_digest,
        "cron",
        hour=cfg.daily_digest_hour_utc,
        minute=cfg.daily_digest_minute_utc,
        id="daily_digest",
        replace_existing=True,
        **_JOB_DEFAULTS,
    )

    # The nightly sweeps share one configurable hour but keep their own
    # fixed minute offsets, so they never hit the database at the same
    # instant no matter which hour the operator moves them to.
    maintenance_hour = cfg.maintenance_hour_utc
    for job, minute, job_id in (
        (cleanup_old_logs, 0, "logs_cleanup"),
        (purge_old_audit_logs, 15, "retention_audit_log"),
        (purge_old_execution_logs, 30, "retention_execution_logs"),
        (purge_old_repo_run_logs, 35, "retention_repo_run_logs"),
        (purge_orphan_run_artifacts, 40, "retention_run_artifacts"),
    ):
        scheduler.add_job(
            job,
            "cron",
            hour=maintenance_hour,
            minute=minute,
            id=job_id,
            replace_existing=True,
            **_JOB_DEFAULTS,
        )

    scheduler.add_job(
        purge_stale_sandboxes_job,
        "interval",
        hours=cfg.sandbox_cleanup_interval_hours,
        id="repo_sandbox_cleanup",
        replace_existing=True,
        **_JOB_DEFAULTS,
    )

    # Freezes is an optional section: when it is switched off Thanos must
    # stop contacting ServiceNow entirely, so the job is removed rather
    # than left registered and short-circuiting.
    if features.is_enabled(features.Feature.freezes):
        scheduler.add_job(
            sync_freeze_calendar_job,
            "cron",
            hour=cfg.snow_sync_hour_utc,
            minute=cfg.snow_sync_minute_utc,
            id="freeze_sync",
            replace_existing=True,
            **_JOB_DEFAULTS,
        )
    else:
        _remove_job_if_present("freeze_sync")

    scheduler.add_job(
        db_backup_job,
        "cron",
        hour=cfg.db_backup_hour_utc,
        minute=cfg.db_backup_minute_utc,
        id="db_backup",
        replace_existing=True,
        **_JOB_DEFAULTS,
    )
    scheduler.add_job(
        user_sync_job,
        "interval",
        hours=cfg.user_sync_interval_hours,
        id="user_sync",
        replace_existing=True,
        **_JOB_DEFAULTS,
    )


def _remove_job_if_present(job_id: str) -> None:
    """Remove a job, tolerating it not being scheduled in the first place."""
    try:
        scheduler.remove_job(job_id)
    except JobLookupError:
        pass


async def start_scheduler() -> None:
    if scheduler.running:
        return
    scheduler.remove_all_jobs()
    await _register_jobs()
    await sync_cloud_backup_job()
    await load_repo_schedule_jobs()
    scheduler.start()


async def resync_jobs() -> None:
    """Rebuild the schedule after a settings change.

    A no-op when the scheduler is not running (tests, or a settings write
    during startup before `start_scheduler`), because `start_scheduler`
    will build the jobs from the new values anyway.
    """
    if not scheduler.running:
        return
    await _register_jobs()
    await sync_cloud_backup_job()
    log.info("scheduler.resynced_after_settings_change")


def stop_scheduler() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)
