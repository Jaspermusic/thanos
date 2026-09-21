"""Tests for job numbers, run history, cancellation and artifacts.

The behaviour under test all follows from one change: a runner run's
history row is written when the run *starts*, not when it ends. That is
what gives a run a job number the UI can show immediately - and it is also
what puts rows in `execution_logs` whose columns still hold their pre-run
defaults. Those defaults look exactly like a failed run, so the tests here
are mostly about proving that nothing mistakes an in-flight run for a
finished one.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient

from app import database as db_module
from app.models.git import GitRepo, RepoScript
from app.models.script import ExecutionLog
from app.services import repo_run_service, runner_stats, scheduler

pytestmark = pytest.mark.asyncio


async def _make_script(owner_id: int) -> tuple[int, int]:
    """Create a repo + script owned by *owner_id*, returning both ids."""
    async with db_module.SessionLocal() as db:
        repo = GitRepo(
            name="tools",
            url="https://github.com/acme/tools.git",
            default_ref="main",
            user_id=owner_id,
        )
        db.add(repo)
        await db.flush()
        script = RepoScript(
            repo_id=repo.id,
            name="deploy",
            entry_path="deploy.sh",
            user_id=owner_id,
        )
        db.add(script)
        await db.commit()
        return repo.id, script.id


async def _add_run(
    script_id: int,
    *,
    owner_id: int | None,
    finished: bool,
    success: bool = True,
    cancelled: bool = False,
    age_days: int = 0,
    args: list[str] | None = None,
    artifacts: list[dict] | None = None,
) -> int:
    now = datetime.now(timezone.utc) - timedelta(days=age_days)
    async with db_module.SessionLocal() as db:
        row = ExecutionLog(
            script_name="tools/deploy",
            task_ref="adhoc",
            triggered_by="admin",
            params={"repo": "tools", "args": args or []},
            success=success,
            returncode=0 if success else 1,
            output="hello",
            duration_s=1.5,
            started_at=now,
            finished_at=now if finished else None,
            run_id=f"run-{script_id}-{age_days}-{int(finished)}-{int(success)}",
            cancelled=cancelled,
            repo_script_id=script_id,
            run_owner_id=owner_id,
            artifacts=artifacts or [],
        )
        db.add(row)
        await db.commit()
        return int(row.id)


async def _admin_id(client: AsyncClient, token: str) -> int:
    me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    return int(me.json()["id"])


# ---------------------------------------------------------------------------
# An in-flight row must not be mistaken for a failure
# ---------------------------------------------------------------------------


async def test_running_row_is_not_counted_as_a_failure(client: AsyncClient, admin_token: str):
    """A running row carries success=False by default. If the admin usage
    report counted it, every long deployment would show up as a failure
    while it was still going fine."""
    user_id = await _admin_id(client, admin_token)
    _, script_id = await _make_script(user_id)
    await _add_run(script_id, owner_id=user_id, finished=True, success=True)
    await _add_run(script_id, owner_id=user_id, finished=False)

    async with db_module.SessionLocal() as db:
        overview = await runner_stats.overview(db)

    assert overview["totals"]["failure_count"] == 0
    assert overview["totals"]["success_count"] == 1
    assert overview["totals"]["total_runs"] == 1


async def test_retention_never_deletes_a_running_row(client: AsyncClient, admin_token: str):
    """A run older than the retention window can still be executing - the
    window is measured from its *start*. Deleting it would orphan the live
    run, and its finalizer would then update nothing."""
    user_id = await _admin_id(client, admin_token)
    _, script_id = await _make_script(user_id)
    old_finished = await _add_run(script_id, owner_id=user_id, finished=True, age_days=90)
    old_running = await _add_run(script_id, owner_id=user_id, finished=False, age_days=90)

    deleted = await scheduler.purge_old_repo_run_logs()
    assert deleted >= 1

    async with db_module.SessionLocal() as db:
        assert await db.get(ExecutionLog, old_finished) is None
        assert await db.get(ExecutionLog, old_running) is not None


async def test_admin_delete_helpers_skip_running_rows(client: AsyncClient, admin_token: str):
    user_id = await _admin_id(client, admin_token)
    _, script_id = await _make_script(user_id)
    await _add_run(script_id, owner_id=user_id, finished=True)
    running = await _add_run(script_id, owner_id=user_id, finished=False)

    async with db_module.SessionLocal() as db:
        count, _ = await runner_stats.delete_runner_logs_for_user(db, user_id)
    assert count == 1

    async with db_module.SessionLocal() as db:
        assert await db.get(ExecutionLog, running) is not None


async def test_reconcile_closes_out_interrupted_runs(client: AsyncClient, admin_token: str):
    """After a restart there is no task alive to finish these rows, so
    startup has to close them or they show as running forever."""
    user_id = await _admin_id(client, admin_token)
    _, script_id = await _make_script(user_id)
    running = await _add_run(script_id, owner_id=user_id, finished=False)

    assert await repo_run_service.reconcile_interrupted_runs() == 1

    async with db_module.SessionLocal() as db:
        row = await db.get(ExecutionLog, running)
        assert row.finished_at is not None
        assert row.cancelled is True
        assert row.success is False

    # Idempotent: nothing left unfinished to reconcile.
    assert await repo_run_service.reconcile_interrupted_runs() == 0


# ---------------------------------------------------------------------------
# The runs API
# ---------------------------------------------------------------------------


async def test_run_history_and_detail(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    user_id = await _admin_id(client, admin_token)
    _, script_id = await _make_script(user_id)
    finished = await _add_run(script_id, owner_id=user_id, finished=True, args=["--dry-run"])
    running = await _add_run(script_id, owner_id=user_id, finished=False)

    listing = await client.get(f"/api/git/scripts/{script_id}/runs", headers=headers)
    assert listing.status_code == 200
    rows = listing.json()
    # Newest first, and the live one is reported as running rather than failed.
    assert [r["job_number"] for r in rows] == [running, finished]
    assert rows[0]["status"] == "running"
    assert rows[1]["status"] == "success"
    # The list must stay cheap: no output field at all.
    assert "output" not in rows[0]

    detail = await client.get(f"/api/git/runs/{finished}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["output"] == "hello"
    assert detail.json()["args"] == ["--dry-run"]


async def test_history_limit_is_capped(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    user_id = await _admin_id(client, admin_token)
    _, script_id = await _make_script(user_id)
    for i in range(3):
        await _add_run(script_id, owner_id=user_id, finished=True, age_days=i)

    assert len((await client.get(f"/api/git/scripts/{script_id}/runs?limit=1", headers=headers)).json()) == 1
    # An absurd limit is clamped, not rejected.
    huge = await client.get(f"/api/git/scripts/{script_id}/runs?limit=100000", headers=headers)
    assert huge.status_code == 200
    assert len(huge.json()) == 3


async def test_runs_of_a_private_script_are_invisible_to_another_user(client: AsyncClient, admin_token: str):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    admin_id = await _admin_id(client, admin_token)
    _, script_id = await _make_script(admin_id)
    job = await _add_run(script_id, owner_id=admin_id, finished=True)

    created = await client.post(
        "/api/auth/users",
        json={"username": "otheruser", "password": "Str0ngPassw0rd!", "email": "o@x.com"},
        headers=admin_headers,
    )
    assert created.status_code in (200, 201)
    login = await client.post(
        "/api/auth/login",
        data={"username": "otheruser", "password": "Str0ngPassw0rd!"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    other = {"Authorization": f"Bearer {login.json()['access_token']}"}

    assert (await client.get(f"/api/git/runs/{job}", headers=other)).status_code == 404
    assert (await client.get(f"/api/git/scripts/{script_id}/runs", headers=other)).status_code == 404
    assert (await client.post(f"/api/git/runs/{job}/cancel", headers=other)).status_code == 404
    assert (await client.post(f"/api/git/runs/{job}/rerun", headers=other)).status_code == 404


async def test_cancelling_a_finished_run_is_not_an_error(client: AsyncClient, admin_token: str):
    """Losing the race is the outcome the user wanted anyway."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    user_id = await _admin_id(client, admin_token)
    _, script_id = await _make_script(user_id)
    job = await _add_run(script_id, owner_id=user_id, finished=True)

    res = await client.post(f"/api/git/runs/{job}/cancel", headers=headers)
    assert res.status_code == 200
    assert res.json()["cancelled"] is False


async def test_cancelling_an_orphaned_run_closes_it_out(client: AsyncClient, admin_token: str):
    """The row says running but no task owns it - the server restarted
    mid-run. Cancelling has to be able to clear that state."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    user_id = await _admin_id(client, admin_token)
    _, script_id = await _make_script(user_id)
    job = await _add_run(script_id, owner_id=user_id, finished=False)

    res = await client.post(f"/api/git/runs/{job}/cancel", headers=headers)
    assert res.status_code == 200
    assert res.json()["cancelled"] is True

    async with db_module.SessionLocal() as db:
        row = await db.get(ExecutionLog, job)
        assert row.finished_at is not None
        assert row.cancelled is True


# ---------------------------------------------------------------------------
# Artifacts
# ---------------------------------------------------------------------------


async def test_artifact_download_and_traversal_refusal(client: AsyncClient, admin_token: str, monkeypatch, tmp_path):
    headers = {"Authorization": f"Bearer {admin_token}"}
    user_id = await _admin_id(client, admin_token)
    _, script_id = await _make_script(user_id)
    job = await _add_run(
        script_id,
        owner_id=user_id,
        finished=True,
        artifacts=[{"name": "reports/summary.csv", "size_bytes": 5}],
    )

    from app.services import repo_runner

    monkeypatch.setattr(repo_runner, "artifacts_root", lambda: tmp_path)
    stored = tmp_path / str(job) / "reports" / "summary.csv"
    stored.parent.mkdir(parents=True)
    stored.write_text("a,b\n")
    # A file the run never recorded, sitting where a traversal would land.
    (tmp_path / "secret.txt").write_text("nope")

    ok = await client.get(f"/api/git/runs/{job}/artifacts/reports/summary.csv", headers=headers)
    assert ok.status_code == 200
    assert ok.content == b"a,b\n"
    # Never rendered inline: this is untrusted script output.
    assert ok.headers["content-type"] == "application/octet-stream"

    # Not in the recorded manifest -> refused, whatever is on disk.
    assert (await client.get(f"/api/git/runs/{job}/artifacts/secret.txt", headers=headers)).status_code == 404
    escape = await client.get(f"/api/git/runs/{job}/artifacts/../secret.txt", headers=headers)
    assert escape.status_code == 404


# ---------------------------------------------------------------------------
# ensure_go_env must not leak server secrets
# ---------------------------------------------------------------------------


async def test_ensure_go_env_probe_uses_the_scrubbed_env(tmp_path, monkeypatch):
    """The `go version` probe in `ensure_go_env` must run with the sandbox's
    scrubbed environment, not the server's.

    Inheriting `os.environ` would hand THANOS_SECRET_KEY and the database URL
    to a binary resolved off PATH. This asserts on the env actually handed to
    `create_subprocess_exec`, so reverting the `env=` argument fails the test
    - checking `build_environment` alone would not."""
    import asyncio as _asyncio

    from app.services import repo_runner

    sandbox = repo_runner.Sandbox(
        root=tmp_path / "root",
        repo=tmp_path / "root" / "repo",
        home=tmp_path / "root" / "home",
        tmp=tmp_path / "root" / "tmp",
        cache=tmp_path / "root" / "cache",
        venv=tmp_path / "root" / "venv",
        artifacts=tmp_path / "root" / "artifacts",
    )
    monkeypatch.setattr(repo_runner.shutil, "which", lambda _name: "/usr/bin/go")
    monkeypatch.setenv("THANOS_SECRET_KEY", "super-secret-do-not-leak")

    captured: dict = {}

    class _FakeProc:
        returncode = 0

        async def communicate(self):
            return (b"go version go1.22.0 linux/amd64", b"")

    async def _fake_exec(*args, **kwargs):
        captured["env"] = kwargs.get("env")
        return _FakeProc()

    monkeypatch.setattr(_asyncio, "create_subprocess_exec", _fake_exec)

    lines: list[str] = []
    assert await repo_runner.ensure_go_env(sandbox=sandbox, on_line=lines.append) is True

    env = captured["env"]
    assert env is not None, "the probe must pass an explicit env, not inherit os.environ"
    assert "THANOS_SECRET_KEY" not in env
    assert env["HOME"] == str(sandbox.home)
    # The Go workspace vars must be present so the probe sees the same
    # toolchain configuration the run itself will use.
    assert env["GOPATH"] == str(sandbox.root / "go")


# ---------------------------------------------------------------------------
# Finalization must survive a second CancelledError
# ---------------------------------------------------------------------------


async def test_finalize_run_is_shielded():
    """The finalization coroutine in _run_and_finalize is wrapped with
    asyncio.shield so a second CancelledError (e.g. server shutdown
    arriving while the first cancel is already propagating through the
    finally block) cannot abort the await and leave the row permanently
    'running'.

    We verify by checking that the source code of _run_and_finalize
    contains asyncio.shield wrapping _finalize_run — a structural test
    that catches regressions without needing to simulate a double-cancel
    race in a unit test."""
    import inspect

    source = inspect.getsource(repo_run_service._run_and_finalize)
    assert "asyncio.shield" in source, (
        "_run_and_finalize must shield its finalization to survive a second CancelledError"
    )
    assert "_finalize_run(" in source, "_run_and_finalize must delegate finalization to _finalize_run"
