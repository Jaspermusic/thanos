"""Tests for the shared run-log backlog/publish plumbing in script_runner.

The Script Registry execution engine that used to also live in this module
(validate_entry, param coercion, shell spawning) was removed when the
registry was decommissioned in favour of Runner. What is left here is
infrastructure Runner's `repo_run_service` still depends on.
"""


async def test_run_backlog_is_capped_for_late_subscribers(monkeypatch):
    from app.config import settings
    from app.services import script_runner

    monkeypatch.setattr(settings, "script_max_output_lines", 5)
    run_id = "backlog-cap-test"
    script_runner._RUN_BACKLOG.pop(run_id, None)
    try:
        for i in range(100):
            script_runner._publish(run_id, f"line-{i}")
        backlog = script_runner._RUN_BACKLOG[run_id]
        assert len(backlog) == 6
        assert "truncated" in backlog[-1]
    finally:
        script_runner._RUN_BACKLOG.pop(run_id, None)
        script_runner._RUN_SUBSCRIBERS.pop(run_id, None)
