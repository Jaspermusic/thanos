"""Verify that a run cancelled while queued still finalizes properly.

Regression test for the bug where CancelledError during semaphore
acquisition left the run stuck as 'running: true' forever — every
attached WebSocket would wait for an EOF sentinel that never arrived.
"""

import asyncio

import pytest

from app.services import script_runner


@pytest.fixture(autouse=True)
def _fresh_semaphore():
    """Each test needs a semaphore bound to its own event loop."""
    script_runner._run_semaphore = None
    yield
    script_runner._run_semaphore = None


async def test_repo_run_cancellation_finalizes_run():
    """A repo run cancelled while waiting for its slot must still be
    marked finished (not stuck as 'running' forever)."""
    from unittest.mock import MagicMock

    from app.services import repo_run_service

    # Fill the semaphore so the next run has to wait.
    sem = script_runner._get_run_semaphore()
    for _ in range(sem._value):
        await sem.acquire()

    run_id = script_runner.begin_run()

    mock_script = MagicMock()
    mock_script.name = "test_script"
    mock_repo = MagicMock()
    mock_repo.url = "https://github.com/test/repo"

    task = asyncio.create_task(
        repo_run_service._run_with_slot(
            run_id=run_id,
            # No row was created for this run, so finalization finds nothing
            # to update - which is exactly the "row purged mid-run" case that
            # must not raise out of the cancellation path.
            job_number=0,
            script=mock_script,
            repo=mock_repo,
            token=None,
            triggered_by="test",
            task_ref="test",
            extra_args=[],
            run_as_user_id=None,
        )
    )
    # Let the task reach the semaphore wait.
    await asyncio.sleep(0.05)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    status = script_runner.get_status(run_id)
    assert status is not None
    assert status["running"] is False, "Run must be finalized even when cancelled"
    assert status["success"] is False

    # Clean up run state.
    script_runner._RUN_BACKLOG.pop(run_id, None)
    script_runner._RUN_SUBSCRIBERS.pop(run_id, None)
    script_runner._RUN_STATUS.pop(run_id, None)


async def test_a_late_cancellation_cannot_overwrite_a_finished_runs_result():
    """A run that already recorded its real outcome must not be relabelled.

    Server shutdown cancels the task *while* `_run_and_finalize` is in its
    own `finally`. The outcome is therefore already recorded by the time
    CancelledError reaches the handler in `_run_with_slot`. Finalizing
    unconditionally there would overwrite a genuine success with
    returncode -1, publish a second EOF and schedule a second cleanup.
    """
    run_id = script_runner.begin_run()
    # The run completes normally and records its real result.
    script_runner.finish_run(run_id, success=True, returncode=0, duration_s=1.25)

    # The cancellation now arrives, too late to matter.
    finalized = script_runner.finish_run_if_running(run_id, success=False, returncode=-1, duration_s=0.0)

    assert finalized is False, "A finished run must not be finalized a second time"
    status = script_runner.get_status(run_id)
    assert status is not None
    assert status["success"] is True, "The genuine result must survive a late cancellation"
    assert status["returncode"] == 0
    assert status["duration_s"] == 1.25

    script_runner._RUN_BACKLOG.pop(run_id, None)
    script_runner._RUN_SUBSCRIBERS.pop(run_id, None)
    script_runner._RUN_STATUS.pop(run_id, None)


async def test_a_still_running_run_is_finalized_by_cancellation():
    """The guard must not defeat the fix it protects: a genuinely running
    run still gets finalized so attached WebSockets receive their EOF."""
    run_id = script_runner.begin_run()

    finalized = script_runner.finish_run_if_running(run_id, success=False, returncode=-1, duration_s=0.0)

    assert finalized is True
    status = script_runner.get_status(run_id)
    assert status is not None
    assert status["running"] is False
    assert status["success"] is False

    script_runner._RUN_BACKLOG.pop(run_id, None)
    script_runner._RUN_SUBSCRIBERS.pop(run_id, None)
    script_runner._RUN_STATUS.pop(run_id, None)
