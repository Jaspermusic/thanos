"""Shared async run-lifecycle plumbing: launching, streaming, and finalizing
runs, used by Runner's repo-script execution engine (`repo_run_service.py`).

Every run is launched as a supervised asyncio task so it never blocks the
request thread (or anyone else's session), its stdout/stderr is streamed
line-by-line to any connected WebSocket clients in real time, and a durable
ExecutionLog row is written to the database the moment it finishes (or
fails) - full audit trail.

This module used to also contain the execution engine for the old
built-in Script Registry (decommissioned in favour of Runner); only the
plumbing shared with Runner remains here.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import structlog

from app.config import settings

log = structlog.get_logger()

# run_id -> backlog of log lines already produced (for late websocket joiners)
_RUN_BACKLOG: dict[str, list[str]] = {}
# run_id -> list of subscriber queues currently listening live
_RUN_SUBSCRIBERS: dict[str, list[asyncio.Queue]] = {}
# run_id -> status dict {running, success, returncode, duration_s}
_RUN_STATUS: dict[str, dict[str, Any]] = {}

# Strong references to the fire-and-forget tasks this module starts.
# `asyncio.create_task` only holds a *weak* reference, so a task nobody
# keeps can be garbage-collected mid-flight - the documented way to lose a
# running script with no error anywhere. Entries remove themselves on
# completion.
_BACKGROUND_TASKS: set[asyncio.Task] = set()

# run_id -> the task executing that run, so a cancel request can reach it.
# Cleared by the same TTL sweep that evicts the rest of a run's state.
_RUN_TASKS: dict[str, asyncio.Task] = {}

# Runs somebody explicitly asked to stop. Read during finalization, which
# happens after the cancellation has already propagated, so the outcome can
# be recorded as "cancelled" rather than as a generic failure.
_CANCEL_REQUESTED: set[str] = set()

# Limits how many scripts may run at once (see
# settings.script_max_concurrent_runs). Created lazily because a
# Semaphore binds to the running event loop, and this module is imported
# long before one exists.
_run_semaphore: asyncio.Semaphore | None = None


def _spawn(coro, *, description: str) -> asyncio.Task:
    """Start a background task, keep a reference to it, and make sure a
    failure is logged rather than swallowed into a bare 'Task exception was
    never retrieved' warning at some random later point."""
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)

    def _done(finished: asyncio.Task) -> None:
        _BACKGROUND_TASKS.discard(finished)
        if finished.cancelled():
            return
        exc = finished.exception()
        if exc is not None:
            log.error("script.background_task_failed", task=description, error=str(exc))

    task.add_done_callback(_done)
    return task


def _get_run_semaphore() -> asyncio.Semaphore:
    global _run_semaphore
    if _run_semaphore is None:
        _run_semaphore = asyncio.Semaphore(max(1, settings.script_max_concurrent_runs))
    return _run_semaphore


def active_run_count() -> int:
    """How many runs are currently executing - surfaced on the Runner page
    so an operator can see why their run is queued."""
    return sum(1 for status in _RUN_STATUS.values() if status.get("running"))


# ---------------------------------------------------------------------------
# Shared run lifecycle
#
# The repo-backed runner (app/services/repo_run_service.py) executes an
# entirely different kind of workload, but from the client's point of view a
# run is a run: same run_id, same WebSocket stream, same status poll, same
# concurrency budget. These helpers are the seam that lets it reuse all of
# that plumbing instead of standing up a parallel, subtly-divergent copy.
# ---------------------------------------------------------------------------


def begin_run() -> str:
    """Register a new run and return its id, ready to be streamed to."""
    run_id = str(uuid.uuid4())
    _RUN_STATUS[run_id] = {"running": True, "success": None, "returncode": None, "duration_s": None}
    _RUN_BACKLOG[run_id] = []
    return run_id


def publish(run_id: str, line: str) -> None:
    """Append one line to a run's stream. Safe to call from any runner."""
    _publish(run_id, line)


def finish_run(run_id: str, *, success: bool, returncode: int, duration_s: float) -> None:
    """Mark a run finished, signal EOF to listeners and schedule state
    eviction. Must be called exactly once per `begin_run`, from a `finally`,
    or WebSocket clients hang forever waiting for a sentinel."""
    _RUN_STATUS[run_id] = {
        "running": False,
        "success": success,
        "returncode": returncode,
        "duration_s": duration_s,
    }
    _publish_eof(run_id)
    _schedule_cleanup(run_id)


def finish_run_if_running(run_id: str, *, success: bool, returncode: int, duration_s: float) -> bool:
    """Finalize a run only if it has not already been finalized.

    `finish_run` must run exactly once per `begin_run`, but a cancellation
    can arrive *after* the run has already recorded its real outcome - a
    server shutdown cancels the task while `_run_and_finalize` is in its
    own `finally`, for example. Finalizing unconditionally from a
    `CancelledError` handler would then overwrite a genuine success with a
    bogus 'cancelled' result, publish a second EOF and schedule a second
    cleanup. Returns True only if this call was the one that finalized.
    """
    status = _RUN_STATUS.get(run_id)
    if status is None or not status.get("running"):
        return False
    finish_run(run_id, success=success, returncode=returncode, duration_s=duration_s)
    return True


def register_run_task(run_id: str, task: asyncio.Task) -> None:
    """Remember the task driving *run_id* so it can be cancelled later.

    Held separately from `_BACKGROUND_TASKS` because that set is keyed by
    nothing - it exists to keep tasks from being garbage collected - and a
    cancel request arrives with a run id, not a task object.
    """
    _RUN_TASKS[run_id] = task


def request_cancel(run_id: str) -> bool:
    """Ask a run to stop. Returns True if a live run was signalled.

    The flag is set *before* the task is cancelled, and deliberately
    outlives the cancellation: finalization runs afterwards and needs to
    know that this run ended because somebody stopped it, not because the
    script failed. Without the flag a cancelled run is indistinguishable
    from an ordinary non-zero exit in the history.
    """
    task = _RUN_TASKS.get(run_id)
    status = _RUN_STATUS.get(run_id)
    if task is None or task.done() or status is None or not status.get("running"):
        return False
    _CANCEL_REQUESTED.add(run_id)
    task.cancel()
    return True


def cancel_requested(run_id: str) -> bool:
    """Whether somebody asked this run to stop."""
    return run_id in _CANCEL_REQUESTED


def spawn(coro, *, description: str) -> asyncio.Task:
    """Start a tracked background task with failure logging."""
    return _spawn(coro, description=description)


def run_slot() -> asyncio.Semaphore:
    """The shared concurrency budget. Repo runs count against the same limit
    as built-in scripts because they consume the same finite resource: this
    machine."""
    return _get_run_semaphore()


def slot_is_busy() -> bool:
    return _get_run_semaphore().locked()


def _publish(run_id: str, line: str) -> None:
    """Append one line to a run's replay backlog and push it to any live
    listeners.

    The backlog is capped: it is held in memory for the lifetime of the
    run plus a 15-minute grace period, so an unbounded one is a direct
    path from "someone ran a chatty script" to "the server ran out of
    memory". Live subscribers still receive every line - only the replay
    buffer for late joiners is truncated.
    """
    backlog = _RUN_BACKLOG.setdefault(run_id, [])
    cap = settings.script_max_output_lines
    if len(backlog) < cap:
        backlog.append(line)
    elif len(backlog) == cap:
        backlog.append(f"[thanos] output truncated after {cap} lines - see the saved log file for the rest")
    for q in _RUN_SUBSCRIBERS.get(run_id, []):
        q.put_nowait(line)


def _publish_eof(run_id: str) -> None:
    """Signal end-of-stream to live subscribers WITHOUT polluting the
    backlog (the backlog is replayed as literal log lines to late joiners,
    so it must never contain the None sentinel)."""
    for q in _RUN_SUBSCRIBERS.get(run_id, []):
        q.put_nowait(None)


def subscribe(run_id: str) -> tuple[list[str], asyncio.Queue]:
    """Returns (backlog_so_far, live_queue). Caller should replay backlog
    first, then await queue.get() in a loop until it yields None (EOF)."""
    q: asyncio.Queue = asyncio.Queue()
    _RUN_SUBSCRIBERS.setdefault(run_id, []).append(q)
    return list(_RUN_BACKLOG.get(run_id, [])), q


def unsubscribe(run_id: str, q: asyncio.Queue) -> None:
    subs = _RUN_SUBSCRIBERS.get(run_id, [])
    if q in subs:
        subs.remove(q)


def get_status(run_id: str) -> dict[str, Any] | None:
    return _RUN_STATUS.get(run_id)


# How long finished run state is kept around for late-joining WebSocket
# clients / status polls before being evicted. Without this, _RUN_BACKLOG /
# _RUN_STATUS / _RUN_SUBSCRIBERS grow without bound for the lifetime of the
# process (every run's full stdout/stderr backlog retained forever).
_RUN_STATE_TTL_SECONDS = 15 * 60

# Buffer size for reading a subprocess's stdout. Also the point at which a
# single "line" with no newline is force-flushed instead of being buffered
# indefinitely.
_STREAM_CHUNK_BYTES = 256 * 1024

# How much of a run's output is kept in the ExecutionLog row (head + tail);
# the complete output is always written to the log file on disk.
_DB_OUTPUT_CHARS = 200_000
_DB_OUTPUT_TAIL_CHARS = 20_000


def clamp_db_output(output: str) -> str:
    """Trim a run's output down to what is worth storing in the DB row.

    Every execution log row is read back by the Runner and Audit pages, so
    a multi-megabyte TEXT column bloats both the database file and those
    JSON responses for no benefit. Head *and* tail are kept because the two
    ends are the useful parts: what the run was doing when it started, and
    how it failed.
    """
    if len(output) <= _DB_OUTPUT_CHARS:
        return output
    head = output[: _DB_OUTPUT_CHARS - _DB_OUTPUT_TAIL_CHARS]
    tail = output[-_DB_OUTPUT_TAIL_CHARS:]
    return (
        f"{head}\n\n[thanos] ... {len(output) - len(head) - len(tail)} characters omitted, "
        f"full output saved under data/logs ...\n\n{tail}"
    )


def _schedule_cleanup(run_id: str) -> None:
    async def _cleanup() -> None:
        await asyncio.sleep(_RUN_STATE_TTL_SECONDS)
        _RUN_BACKLOG.pop(run_id, None)
        _RUN_SUBSCRIBERS.pop(run_id, None)
        _RUN_STATUS.pop(run_id, None)
        _RUN_TASKS.pop(run_id, None)
        _CANCEL_REQUESTED.discard(run_id)

    _spawn(_cleanup(), description=f"cleanup:{run_id}")
