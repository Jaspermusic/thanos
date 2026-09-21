"""Orchestration for repo-backed script runs.

`repo_runner` knows how to do each individual dangerous thing safely
(clone, sandbox, apply limits, stream, redact). This module is the part
that decides *what order* those happen in, hands the result to the same
run-lifecycle plumbing the built-in script runner uses, and guarantees the
sandbox is destroyed no matter how the run ends.

The split matters: `repo_runner` is the security surface and is worth
reading line by line, while this file is ordinary control flow. Keeping
policy out of the former means a change to "what a run does" cannot
accidentally weaken "what a run is allowed to do".
"""

from __future__ import annotations

import asyncio
import shlex
import time
from datetime import datetime, timezone

import structlog
from sqlalchemy import update

from app.config import settings
from app.models.git import GitRepo, RepoScript
from app.models.script import ExecutionLog
from app.services import repo_runner, script_runner, stages

log = structlog.get_logger()


def resolve_timeout(script: RepoScript) -> int:
    """The wall-clock budget for one run.

    A per-script override is honoured but clamped to the global maximum:
    the point of the override is to let a *quick* script fail fast, not to
    let any one script hold an execution slot for longer than the operator
    of this server has agreed to.
    """
    ceiling = max(1, settings.script_timeout_seconds)
    requested = script.timeout_seconds or ceiling
    return max(1, min(requested, ceiling))


def parse_args(raw: str) -> list[str]:
    """Split the stored argument string the way a shell would.

    `shlex` rather than `str.split()` so quoted arguments containing spaces
    survive, and it is only ever *splitting* - the result is passed to
    `execvp` as an argv list, never re-joined into a command line, so there
    is no shell for a metacharacter to reach.
    """
    if not raw or not raw.strip():
        return []
    try:
        return shlex.split(raw)
    except ValueError as exc:
        raise repo_runner.RepoRunError(f"Could not parse arguments {raw!r}: {exc}") from exc


async def execute_repo_script(
    *,
    script: RepoScript,
    repo: GitRepo,
    token: str | None,
    triggered_by: str,
    task_ref: str = "adhoc",
    extra_args: list[str] | None = None,
    run_as_user_id: int | None = None,
) -> tuple[str, int]:
    """Start a repo-backed run and return its ``(run_id, job_number)``.

    Returns as soon as the run is registered - exactly like
    `script_runner.execute` - so the HTTP request that triggered it can
    respond straight away and the client can attach to the log stream.

    The history row is written *now*, before the work starts, rather than
    at the end. That is what gives the run a job number the caller can
    show immediately, lets it be listed while it is still going, and lets
    it be cancelled or inspected by a second browser tab that never saw
    the response to this call. The cost is that the table now contains
    unfinished rows, which is why `finished_at IS NULL` is the definition
    of "still running" everywhere else.

    `run_as_user_id` is the identity whose secrets the run may read. It is
    passed explicitly rather than inferred from `triggered_by` because a
    scheduled run has no HTTP caller: it executes as the user who created
    the schedule, and that has to be an unambiguous integer, not a string
    that might be a username or might be `cron:7`.
    """
    args = list(extra_args or [])
    run_id = script_runner.begin_run()
    try:
        job_number = await _create_run_row(
            script=script,
            repo=repo,
            task_ref=task_ref,
            triggered_by=triggered_by,
            run_id=run_id,
            extra_args=args,
            run_as_user_id=run_as_user_id,
        )
    except Exception:
        # `begin_run` already registered the run, so anything that attached
        # to its stream in the meantime is waiting for an EOF sentinel that
        # nothing else will ever send. Release them before propagating.
        script_runner.finish_run_if_running(run_id, success=False, returncode=-1, duration_s=0.0)
        raise

    task = script_runner.spawn(
        _run_with_slot(
            run_id=run_id,
            job_number=job_number,
            script=script,
            repo=repo,
            token=token,
            triggered_by=triggered_by,
            task_ref=task_ref,
            extra_args=args,
            run_as_user_id=run_as_user_id,
        ),
        description=f"repo-run:{script.name}:{run_id}",
    )
    script_runner.register_run_task(run_id, task)
    return run_id, job_number


async def _run_with_slot(*, run_id: str, job_number: int, **kwargs) -> None:
    """Queue behind the shared concurrency limit, then run.

    Repo runs share the budget with built-in scripts deliberately: they
    compete for the same CPU, memory and disk, so counting them separately
    would let the server be oversubscribed by exactly the amount the limit
    was supposed to prevent.
    """
    if script_runner.slot_is_busy():
        script_runner.publish(
            run_id,
            f"[thanos] queued - {settings.script_max_concurrent_runs} runs already in progress",
        )
    try:
        async with script_runner.run_slot():
            await _run_and_finalize(run_id=run_id, job_number=job_number, **kwargs)
    except asyncio.CancelledError:
        # A cancellation while queued (server shutdown, explicit cancel)
        # must still finalize the run, otherwise every attached WebSocket
        # waits forever for an EOF that never arrives and the run shows as
        # perpetually 'running' in the UI. Guarded so a cancellation that
        # arrives after the run already finished cannot overwrite its real
        # result with a bogus one.
        if script_runner.finish_run_if_running(run_id, success=False, returncode=-1, duration_s=0.0):
            script_runner.publish(run_id, "[thanos] run cancelled")
            # The run never reached `_run_and_finalize`, so its row is still
            # sitting there unfinished. Close it out here or it stays
            # "running" until the next server restart reconciles it.
            # Wrapped because this runs while a cancellation is propagating:
            # a database error here must not replace the CancelledError the
            # caller is waiting for, and startup reconciliation is the
            # backstop if it does fail.
            try:
                await _finalize_run_row(
                    job_number=job_number,
                    success=False,
                    returncode=-1,
                    output="[thanos] run cancelled before it started",
                    duration=0.0,
                    stage_timeline=[],
                    cancelled=True,
                    artifacts=[],
                )
            except Exception as exc:  # noqa: BLE001 - must not mask the cancellation
                log.error("repo_run.cancel_finalize_failed", run_id=run_id, error=str(exc))
        raise


async def _run_and_finalize(
    *,
    run_id: str,
    job_number: int,
    script: RepoScript,
    repo: GitRepo,
    token: str | None,
    triggered_by: str,
    task_ref: str,
    extra_args: list[str],
    run_as_user_id: int | None = None,
) -> None:
    """The whole run, with finalization guaranteed.

    Two `finally` responsibilities that must never be skipped:
    the sandbox is deleted (otherwise a crash leaks a working copy and its
    disk), and the run is marked finished (otherwise every attached
    WebSocket waits forever for an EOF sentinel that never arrives and the
    run shows as perpetually 'running').
    """
    started = time.time()
    sandbox: repo_runner.Sandbox | None = None
    returncode = -1
    lines: list[str] = []
    artifacts: list[dict] = []
    # Everything the token could appear in gets scrubbed before it is
    # streamed, logged or persisted. git is capable of echoing a URL with
    # credentials back in an error message, so this is not hypothetical.
    secrets: tuple[str, ...] = tuple(s for s in (token,) if s)

    tracker = stages.StageTracker(stages.make_marker_prefix())

    def emit(line: str) -> None:
        # Reads `secrets` at call time, not at definition time: user secrets
        # are resolved a few lines below and must be redacted from every
        # line emitted after that point.
        clean = repo_runner.redact(line, secrets)
        lines.append(clean)
        script_runner.publish(run_id, clean)

    def on_output(line: str) -> None:
        """Every line the *script* produces goes through here.

        Stage markers are consumed and replaced with a readable header, so
        the raw marker never reaches the log, the websocket, or the stored
        history. Thanos's own `[thanos] ...` progress lines call `emit`
        directly - they are not script output and must not be scanned for
        markers, or a run whose repo name happened to contain one would
        open a phantom stage.
        """
        opened = tracker.consume(line)
        if opened is None:
            emit(line)
            return
        emit(stages.header_line(opened.name))

    try:
        tracker.begin(stages.SETUP_STAGE)
        emit(stages.header_line(stages.SETUP_STAGE))
        ref = (script.ref or repo.default_ref or "").strip()
        emit(f"[thanos] repo {repo.name} ({repo_runner.normalise_clone_url(repo.url)})")
        emit(f"[thanos] ref: {ref or 'default branch'}")
        if not token:
            # A warning, not a refusal: public repositories clone fine
            # without one, and failing closed here would block a legitimate
            # use case to guard against an error git reports perfectly well
            # on its own.
            emit(
                "[thanos] warning: no GitHub token configured for your account. "
                "Public repositories will still clone; a private one will fail. "
                "Add a Personal Access Token under Settings to fix that."
            )

        secret_env: dict[str, str] = {}
        if run_as_user_id is not None:
            resolved = await _resolve_secrets(run_as_user_id)
            if resolved.unreadable:
                # Refuse rather than run with the variables unset. A script
                # that proceeds without its credential does something
                # unpredictable - often authenticating as nobody against
                # production - and the failure surfaces far from the cause.
                raise repo_runner.RepoRunError(
                    "These secrets could not be decrypted and must be re-entered under "
                    f"Settings before this script can run: {', '.join(resolved.unreadable)}. "
                    "This normally means the server's secret key was changed."
                )
            secret_env = resolved.values
            # Extend redaction *before* anything that could echo a value.
            secrets = (*secrets, *secret_env.values())
            if secret_env:
                emit(
                    "[thanos] secrets available to this run: "
                    + ", ".join(f"{name} ({resolved.sources.get(name, 'personal')})" for name in sorted(secret_env))
                )
                await _mark_secrets_used(resolved.ids)

        sandbox = await asyncio.to_thread(repo_runner.create_sandbox, run_id)

        await repo_runner.clone_repo(
            sandbox=sandbox,
            url=repo.url,
            ref=ref,
            token=token,
            on_line=emit,
        )

        entry_file = repo_runner.resolve_entry_file(sandbox.repo, script.entry_path)
        flow = await _prepare_stages(entry_file=entry_file, tracker=tracker, emit=emit)
        # Cache what was actually in the code we just pulled, so the next
        # person opening this script sees its real pipeline before running
        # anything. Best-effort: a failure to update a display cache must
        # not stop the run it was derived from.
        await _store_flow(script_id=script.id, flow=flow, ref=ref or repo.default_ref or "")

        timeout = resolve_timeout(script)
        deadline = time.time() + timeout

        if repo_runner.wants_virtualenv(script.venv_mode):
            # Inside the run's budget for the same reason setup is: creating
            # it is work the run asked for, and letting it run unbounded
            # would hold an execution slot past the agreed maximum.
            await repo_runner.ensure_virtualenv(
                sandbox=sandbox,
                on_line=emit,
                timeout=max(1, min(120, int(deadline - time.time()))),
            )

        if repo_runner.wants_go_env(script.go_mode):
            # Same budget argument as the virtualenv above: provisioning a
            # toolchain is work this run asked for, so it is paid for out of
            # this run's time, not added on top of it.
            await repo_runner.ensure_go_env(sandbox=sandbox, on_line=emit)

        if script.setup_command.strip():
            setup = await repo_runner.run_setup(
                sandbox=sandbox,
                setup_command=script.setup_command,
                on_line=emit,
                # Setup and the script itself share one budget, so a slow
                # `pip install` eats into the script's time rather than
                # doubling the maximum a run can occupy a slot for.
                timeout=max(1, int(deadline - time.time())),
                extra_env=secret_env,
            )
            if setup.exit_code != 0:
                emit(f"[thanos] setup failed with exit code {setup.exit_code} - not running the entry point")
                returncode = setup.exit_code
                return

        remaining = int(deadline - time.time())
        if remaining <= 0:
            emit("[thanos] setup consumed the entire time budget - not running the entry point")
            returncode = -1
            return

        outcome = await repo_runner.run_entry(
            sandbox=sandbox,
            entry_file=entry_file,
            args=[*parse_args(script.args), *extra_args],
            on_line=on_output,
            timeout=remaining,
            extra_env=secret_env,
        )
        returncode = outcome.exit_code

    except repo_runner.RepoRunError as exc:
        # Expected, explainable failures: a bad entry path, a clone that
        # was refused, an undecryptable secret. The message is written for
        # the person who has to fix it.
        emit(f"[thanos] {repo_runner.redact(str(exc), secrets)}")
        returncode = -1
    except Exception as exc:  # noqa: BLE001 - finalization must happen regardless
        emit(f"[thanos] unexpected error: {repo_runner.redact(str(exc), secrets)}")
        log.error("repo_run.error", script=script.name, run_id=run_id, error=str(exc))
        returncode = -1
    finally:
        # Shielded: a second CancelledError (e.g. server shutdown while a
        # user-cancel is already propagating) must not abort finalization.
        # Without the shield, any ``await`` in this block is a point where
        # the task can be cancelled again, leaving the history row
        # permanently "running" and every attached WebSocket hanging with
        # no EOF.  ``asyncio.shield`` lets the inner coroutine complete
        # even when the outer task is cancelled.
        await asyncio.shield(
            _finalize_run(
                run_id=run_id,
                job_number=job_number,
                script_name=script.name,
                sandbox=sandbox,
                started=started,
                returncode=returncode,
                lines=lines,
                tracker=tracker,
                emit=emit,
                artifacts=artifacts,
            )
        )


async def _finalize_run(
    *,
    run_id: str,
    job_number: int,
    script_name: str,
    sandbox: repo_runner.Sandbox | None,
    started: float,
    returncode: int,
    lines: list[str],
    tracker: "stages.StageTracker",
    emit,
    artifacts: list[dict],
) -> None:
    """All the work that must happen after a run body completes or fails.

    Extracted into its own coroutine so it can be wrapped with
    ``asyncio.shield``. Without the shield, a second ``CancelledError``
    (server shutdown while the first is already propagating) would abort
    an ``await`` in the middle of finalization and leave the history row
    stuck at "running" forever and every attached WebSocket hanging.
    """
    if sandbox is not None:
        # Order matters: the artifacts live *inside* the sandbox, so they
        # have to be copied out before it is deleted. Wrapped so a
        # failure to collect them cannot turn a successful run into a
        # crashed one, and cannot skip the cleanup below either.
        try:
            artifacts = await asyncio.to_thread(
                repo_runner.collect_artifacts,
                sandbox,
                repo_runner.job_artifacts_dir(job_number),
                on_line=emit,
            )
        except Exception as exc:  # noqa: BLE001 - never let this fail a run
            log.error("repo_run.artifacts_failed", run_id=run_id, error=str(exc))
        await asyncio.to_thread(sandbox.cleanup)

    duration = round(time.time() - started, 2)
    cancelled = script_runner.cancel_requested(run_id)
    # A cancelled run is never a success even if the process happened to
    # exit 0 in the moment between the signal and the kill.
    success = returncode == 0 and not cancelled
    stage_timeline = tracker.finish(success=success)
    if cancelled:
        emit("[thanos] run cancelled")
    emit(f"[thanos] finished in {duration}s with exit code {returncode}")

    try:
        await _finalize_run_row(
            job_number=job_number,
            success=success,
            returncode=returncode,
            output="\n".join(lines),
            duration=duration,
            stage_timeline=stage_timeline,
            cancelled=cancelled,
            artifacts=artifacts,
        )
    except Exception as exc:  # noqa: BLE001 - a logging failure must not hide the result
        log.error("repo_run.persist_failed", script=script_name, run_id=run_id, error=str(exc))

    script_runner.finish_run(run_id, success=success, returncode=returncode, duration_s=duration)
    log.info(
        "repo_run.finish",
        script=script_name,
        run_id=run_id,
        job_number=job_number,
        success=success,
        cancelled=cancelled,
        duration_s=duration,
    )


async def refresh_flow(*, script: RepoScript, repo: GitRepo, token: str | None) -> list[str]:
    """Clone the repo and read the script's stages, without running anything.

    Lets someone see the pipeline before they trust it with production,
    which is the whole point of showing a pipeline. It reads the entry
    point and parses comments - it never executes a line of the checkout.

    Deliberately outside the shared run slot: this is a bounded clone plus
    a file read, and queueing it behind long-running deployments would make
    a "show me the stages" button appear broken for minutes at a time. The
    clone's own timeout is what bounds the work.
    """
    sandbox = await asyncio.to_thread(repo_runner.create_sandbox, f"flow-{int(time.time() * 1000)}")
    lines: list[str] = []
    try:
        await repo_runner.clone_repo(
            sandbox=sandbox,
            url=repo.url,
            ref=(script.ref or repo.default_ref or "").strip(),
            token=token,
            on_line=lines.append,
        )
        entry_file = repo_runner.resolve_entry_file(sandbox.repo, script.entry_path)
        source = await asyncio.to_thread(entry_file.read_text, "utf-8", "replace")
        parsed = stages.parse(source, stages.make_marker_prefix())
        # An unmarked script still runs as one block, and the preview has
        # to match what the run will actually show - an empty pipeline
        # reads as "broken", not as "no stages declared".
        return parsed.stages or [stages.DEFAULT_STAGE]
    finally:
        await asyncio.to_thread(sandbox.cleanup)


async def _prepare_stages(*, entry_file, tracker, emit) -> list[str]:
    """Mark up the entry script so it reports its own stages, if it has any.

    Returns the stage names the run will report - never empty, since even
    an unstaged script runs as one block - which the caller caches as the
    script's "flow". Every failure path here is non-fatal and leaves the script
    exactly as it was cloned: staging is a reporting nicety, and it must
    never be the reason somebody's deployment does not run.
    """
    try:
        source = await asyncio.to_thread(entry_file.read_text, "utf-8", "replace")
    except OSError as exc:
        emit(f"[thanos] could not read the entry point to look for stages: {exc}")
        return [stages.DEFAULT_STAGE]

    parsed = stages.parse(source, tracker.marker_prefix)
    for warning in parsed.warnings:
        emit(f"[thanos] {warning}")
    if parsed.content is None:
        # No markers. Leave the file untouched and report one implicit
        # block, so the log for an unmarked script looks exactly as it
        # always did apart from the Setup header above it.
        tracker.plan([stages.DEFAULT_STAGE])
        return [stages.DEFAULT_STAGE]

    if not await stages.syntax_ok(parsed.content):
        # The rewrite produced something bash cannot parse, which means the
        # heredoc tracking was fooled by this particular file. Run the
        # original: a script with unlabelled output is a far better outcome
        # than a script that no longer starts.
        emit("[thanos] stage markers could not be applied safely to this script - running it unstaged")
        tracker.plan([stages.DEFAULT_STAGE])
        return [stages.DEFAULT_STAGE]

    try:
        await asyncio.to_thread(entry_file.write_text, parsed.content, "utf-8")
    except OSError as exc:
        emit(f"[thanos] could not apply stage markers ({exc}) - running unstaged")
        tracker.plan([stages.DEFAULT_STAGE])
        return [stages.DEFAULT_STAGE]

    tracker.plan(parsed.stages)
    emit("[thanos] flow: " + " → ".join([stages.SETUP_STAGE, *parsed.stages]))
    return parsed.stages


async def _store_flow(*, script_id: int, flow: list[str], ref: str) -> None:
    """Cache the stage names last seen in a script.

    On its own short-lived session, and swallowing every error: this
    writes a display cache derived from code that has already been pulled
    and is about to run. Nothing downstream reads it to make a decision, so
    a failure here is invisible and must stay that way rather than taking
    down a deployment that was otherwise fine.
    """
    from sqlalchemy import update

    from app.database import SessionLocal
    from app.models.git import RepoScript

    try:
        async with SessionLocal() as db:
            await db.execute(
                update(RepoScript)
                .where(RepoScript.id == script_id)
                .values(flow_json=flow, flow_updated_at=datetime.now(timezone.utc), flow_ref=ref)
            )
            await db.commit()
    except Exception as exc:  # noqa: BLE001 - a display cache must never fail a run
        log.warning("repo_run.flow_cache_failed", script_id=script_id, error=str(exc))


async def _resolve_secrets(user_id: int):
    """Load and decrypt the run's secrets on a short-lived session.

    Its own session rather than one held for the whole run: a run can last
    minutes, and holding a database connection open for the duration to do
    a few milliseconds of work at the start would tie up the pool for as
    many concurrent runs as are allowed.
    """
    from sqlalchemy import select

    from app.database import SessionLocal  # local import avoids a circular import at module load
    from app.models.team import Team
    from app.services import user_secrets

    async with SessionLocal() as db:
        team_ids = await user_secrets.editor_team_ids(db, user_id)
        names: dict[int, str] = {}
        if team_ids:
            result = await db.execute(select(Team.id, Team.name).where(Team.id.in_(team_ids)))
            names = {row.id: row.name for row in result}
        return await user_secrets.resolve_for_run(db, user_id, names)


async def _mark_secrets_used(secret_ids: list[int]) -> None:
    from app.database import SessionLocal
    from app.services import user_secrets

    async with SessionLocal() as db:
        await user_secrets.mark_used(db, secret_ids)


async def reconcile_interrupted_runs() -> int:
    """Close out runs that were still going when this process last stopped.

    A run's row is created when it starts and finished when it ends, so a
    crash, a `kill -9` or an ordinary restart mid-run leaves a row with
    `finished_at IS NULL` and no task alive to ever finish it. Left alone
    it shows as "running" forever, blocks nothing but confuses everyone,
    and is skipped by the retention job by design.

    Safe to run only at startup, and only then: at that moment no run of
    this process exists yet, so every unfinished row necessarily belongs to
    a previous life. Calling it later would kill live runs' records.

    Returns the number of rows reconciled.
    """
    from app.database import SessionLocal  # local import avoids a circular import at module load

    async with SessionLocal() as db:
        result = await db.execute(
            update(ExecutionLog)
            .where(ExecutionLog.repo_script_id.isnot(None), ExecutionLog.finished_at.is_(None))
            .values(
                finished_at=datetime.now(timezone.utc),
                success=False,
                returncode=-1,
                cancelled=True,
                output=(
                    "[thanos] this run was interrupted - the server stopped while it was in progress. "
                    "Its output was not saved. Re-run it to try again."
                ),
            )
        )
        await db.commit()
        count = int(result.rowcount or 0)

    if count:
        log.warning("repo_run.reconciled_interrupted", count=count)
    return count


async def _create_run_row(
    *,
    script: RepoScript,
    repo: GitRepo,
    task_ref: str,
    triggered_by: str,
    run_id: str,
    extra_args: list[str],
    run_as_user_id: int | None,
) -> int:
    """Insert the history row for a run that is about to start, and return
    its id - which is the job number.

    Reusing the primary key as the job number means there is no counter to
    allocate, no second table to keep in step, and no race between two runs
    starting at once: the database already guarantees a unique, monotonic
    integer per row. The number is global rather than per-script, so "job
    #412" identifies exactly one run with no further context.

    `script_id` stays NULL - it is a FK to the built-in registry and a repo
    script is not in it - and the name is prefixed so history is
    unambiguous about where the code came from.

    The stored `args` are what a re-run replays. They are kept in `params`
    rather than a new column because they are exactly what that JSON blob
    is for: the inputs this particular run was given.
    """
    from app.database import SessionLocal  # local import avoids a circular import at module load

    async with SessionLocal() as db:
        row = ExecutionLog(
            script_id=None,
            script_name=f"{repo.name}/{script.name}",
            task_ref=task_ref,
            triggered_by=triggered_by,
            params={
                "repo": repo.name,
                "entry_path": script.entry_path,
                "ref": script.ref or repo.default_ref,
                "args": extra_args,
            },
            success=False,
            returncode=-1,
            output="",
            duration_s=0.0,
            started_at=datetime.now(timezone.utc),
            finished_at=None,  # the marker for "this run is still going"
            run_id=run_id,
            repo_script_id=script.id,
            run_owner_id=run_as_user_id,
            stages=[],
            artifacts=[],
        )
        db.add(row)
        await db.commit()
        return int(row.id)


async def _finalize_run_row(
    *,
    job_number: int,
    success: bool,
    returncode: int,
    output: str,
    duration: float,
    stage_timeline: list[dict] | None = None,
    cancelled: bool = False,
    artifacts: list[dict] | None = None,
) -> None:
    """Write a run's outcome onto the row created when it started.

    An UPDATE rather than an INSERT, so a run occupies exactly one history
    row for its whole life and anything watching it - the runs list, a
    second browser tab, the cancel endpoint - keeps referring to the same
    job number from start to finish.

    Deliberately tolerant of the row having vanished: an admin can purge
    logs while a run is in flight, and losing the record of a run must not
    raise out of a `finally` block and mask the run's real result.
    """
    from app.database import SessionLocal  # local import avoids a circular import at module load

    db_output = script_runner.clamp_db_output(output)

    async with SessionLocal() as db:
        result = await db.execute(
            update(ExecutionLog)
            .where(ExecutionLog.id == job_number)
            .values(
                success=success,
                returncode=returncode,
                output=db_output,
                duration_s=duration,
                finished_at=datetime.now(timezone.utc),
                stages=stage_timeline or [],
                cancelled=cancelled,
                artifacts=artifacts or [],
            )
        )
        await db.commit()
        if result.rowcount == 0:
            log.warning("repo_run.finalize_missing_row", job_number=job_number)
