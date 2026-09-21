"""Tests for the runner admin endpoints (overview, log deletion, sandbox purge).

Focuses on access control, correct source separation (runner vs built-in),
per-user aggregation, and byte accounting.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from httpx import AsyncClient
from sqlalchemy import select

from app.config import settings
from app.models.script import ExecutionLog, ScriptEntry

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _register(client: AsyncClient, admin_headers: dict, username: str, role: str = "viewer") -> int:
    resp = await client.post(
        "/api/auth/users",
        json={"username": username, "password": "password123", "role": role},
        headers=admin_headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _login(client: AsyncClient, username: str) -> dict:
    resp = await client.post("/api/auth/login", data={"username": username, "password": "password123"})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _get_db_session(client: AsyncClient):
    """Borrow a raw session from the test engine for direct row insertion."""
    from app import database as db_module

    async with db_module.SessionLocal() as session:
        yield session


async def _seed_logs(client: AsyncClient, admin_user_id: int | None):
    """Insert a mix of runner and built-in execution logs directly into the
    DB, returning the count of each type so assertions can be precise."""
    from app import database as db_module

    # A built-in script entry is needed because ExecutionLog.script_id is a
    # FK to script_entries for built-in runs.
    async with db_module.SessionLocal() as db:
        entry = ScriptEntry(name="builtin-check", kind="shell", path="/bin/true")
        db.add(entry)
        await db.flush()

        now = datetime.now(timezone.utc)

        # Two built-in runs (must survive every runner deletion)
        for i in range(2):
            db.add(
                ExecutionLog(
                    script_id=entry.id,
                    script_name="builtin-check",
                    output=f"builtin output {i}" * 20,
                    success=True,
                    duration_s=1.0,
                    started_at=now - timedelta(days=i),
                    finished_at=now - timedelta(days=i),
                )
            )

        # Three runner runs: one recent, one 10-day-old, one 40-day-old
        runner_outputs = ["recent runner output " * 10, "week-old runner" * 5, "old runner data" * 8]
        for idx, (age_days, output, success) in enumerate(
            [
                (0, runner_outputs[0], True),
                (10, runner_outputs[1], False),
                (40, runner_outputs[2], True),
            ]
        ):
            db.add(
                ExecutionLog(
                    script_id=None,
                    script_name=f"runner-script-{idx}",
                    repo_script_id=100 + idx,
                    run_owner_id=admin_user_id,
                    output=output,
                    success=success,
                    duration_s=float(idx + 1),
                    started_at=now - timedelta(days=age_days),
                    finished_at=now - timedelta(days=age_days),
                )
            )

        # One runner run with NULL owner (simulates pre-column data)
        db.add(
            ExecutionLog(
                script_id=None,
                script_name="runner-legacy",
                repo_script_id=999,
                run_owner_id=None,
                output="legacy output" * 3,
                success=True,
                duration_s=0.5,
                started_at=now - timedelta(days=5),
                finished_at=now - timedelta(days=5),
            )
        )

        await db.commit()

    return {
        "builtin_count": 2,
        "runner_count": 4,  # 3 owned + 1 null-owner
        "runner_outputs": runner_outputs + ["legacy output" * 3],
    }


async def _count_logs(client: AsyncClient, *, runner_only: bool = False) -> int:
    from app import database as db_module

    async with db_module.SessionLocal() as db:
        stmt = select(ExecutionLog)
        if runner_only:
            stmt = stmt.where(ExecutionLog.repo_script_id.isnot(None))
        result = await db.execute(stmt)
        return len(result.all())


# ---------------------------------------------------------------------------
# Access control
# ---------------------------------------------------------------------------


async def test_non_admin_gets_403_on_all_runner_endpoints(client: AsyncClient, admin_token: str):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    await _register(client, admin_headers, "plainviewer")
    viewer_headers = await _login(client, "plainviewer")

    for method, path in [
        ("GET", "/api/admin/runner/overview"),
        ("DELETE", "/api/admin/runner/logs?older_than_days=30"),
        ("DELETE", "/api/admin/runner/logs/user/1"),
        ("POST", "/api/admin/runner/sandboxes/purge"),
    ]:
        resp = await client.request(method, path, headers=viewer_headers)
        assert resp.status_code == 403, f"{method} {path}: expected 403, got {resp.status_code}"


# ---------------------------------------------------------------------------
# Overview
# ---------------------------------------------------------------------------


async def test_overview_separates_runner_from_builtin(client: AsyncClient, admin_token: str):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    # Resolve admin user id for seeding
    users_resp = await client.get("/api/auth/users", headers=admin_headers)
    admin_user_id = users_resp.json()[0]["id"]

    seed = await _seed_logs(client, admin_user_id)

    resp = await client.get("/api/admin/runner/overview", headers=admin_headers)
    assert resp.status_code == 200, resp.text
    data = resp.json()

    # Runner totals should count only runner rows
    assert data["totals"]["total_runs"] == seed["runner_count"]

    # Storage must split output bytes by source, and both must be non-zero
    assert data["storage"]["runner_output_bytes"] > 0
    assert data["storage"]["builtin_output_bytes"] > 0

    # The retention config is surfaced
    assert data["storage"]["repo_run_log_retention_days"] == settings.repo_run_log_retention_days


async def test_overview_per_user_includes_null_owner(client: AsyncClient, admin_token: str):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    users_resp = await client.get("/api/auth/users", headers=admin_headers)
    admin_user_id = users_resp.json()[0]["id"]

    await _seed_logs(client, admin_user_id)

    resp = await client.get("/api/admin/runner/overview", headers=admin_headers)
    data = resp.json()

    usernames = [u["username"] for u in data["per_user"]]
    # The admin's runs are present
    assert any(u != "(no owner — predates run_owner_id)" for u in usernames)
    # The null-owner bucket is present and labelled, not dropped
    assert "(no owner — predates run_owner_id)" in usernames

    # Verify output_bytes is non-zero for the admin bucket
    admin_bucket = next(u for u in data["per_user"] if u["user_id"] == admin_user_id)
    assert admin_bucket["output_bytes"] > 0
    assert admin_bucket["total_runs"] == 3


# ---------------------------------------------------------------------------
# DELETE logs by age
# ---------------------------------------------------------------------------


async def test_delete_logs_older_than_removes_only_old_runner_rows(client: AsyncClient, admin_token: str):
    """The most critical assertion: built-in rows must survive any runner
    log deletion, and newer runner rows must survive an age-based one."""
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    users_resp = await client.get("/api/auth/users", headers=admin_headers)
    admin_user_id = users_resp.json()[0]["id"]

    seed = await _seed_logs(client, admin_user_id)
    total_before = await _count_logs(client)

    # Delete runner logs older than 30 days — should remove only the 40-day-old one
    resp = await client.delete("/api/admin/runner/logs?older_than_days=30", headers=admin_headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["rows_deleted"] == 1
    assert body["bytes_freed"] > 0

    # Built-in rows survived
    total_after = await _count_logs(client)
    assert total_after == total_before - 1

    builtin_after = total_after - await _count_logs(client, runner_only=True)
    assert builtin_after == seed["builtin_count"], "built-in logs must not be touched"


async def test_delete_logs_negative_days_rejected(client: AsyncClient, admin_token: str):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.delete("/api/admin/runner/logs?older_than_days=-1", headers=admin_headers)
    assert resp.status_code == 400
    assert "older_than_days" in resp.json()["detail"]


async def test_delete_logs_zero_days_removes_all_runner_logs(client: AsyncClient, admin_token: str):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    users_resp = await client.get("/api/auth/users", headers=admin_headers)
    admin_user_id = users_resp.json()[0]["id"]

    seed = await _seed_logs(client, admin_user_id)

    resp = await client.delete("/api/admin/runner/logs?older_than_days=0", headers=admin_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["rows_deleted"] == seed["runner_count"]
    assert body["bytes_freed"] > 0

    # All runner rows gone, all built-in rows remain
    assert await _count_logs(client, runner_only=True) == 0
    assert await _count_logs(client) == seed["builtin_count"]


# ---------------------------------------------------------------------------
# DELETE logs by user
# ---------------------------------------------------------------------------


async def test_delete_logs_for_user(client: AsyncClient, admin_token: str):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    users_resp = await client.get("/api/auth/users", headers=admin_headers)
    admin_user_id = users_resp.json()[0]["id"]

    seed = await _seed_logs(client, admin_user_id)

    resp = await client.delete(f"/api/admin/runner/logs/user/{admin_user_id}", headers=admin_headers)
    assert resp.status_code == 200
    body = resp.json()
    # 3 of the 4 runner rows belong to admin; the null-owner one stays
    assert body["rows_deleted"] == 3
    assert body["bytes_freed"] > 0

    # Built-in rows untouched
    builtin_after = await _count_logs(client) - await _count_logs(client, runner_only=True)
    assert builtin_after == seed["builtin_count"]


# ---------------------------------------------------------------------------
# Byte accounting
# ---------------------------------------------------------------------------


async def test_byte_accounting_matches_stored_output(client: AsyncClient, admin_token: str):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    users_resp = await client.get("/api/auth/users", headers=admin_headers)
    admin_user_id = users_resp.json()[0]["id"]

    seed = await _seed_logs(client, admin_user_id)
    expected_runner_bytes = sum(len(o) for o in seed["runner_outputs"])

    resp = await client.get("/api/admin/runner/overview", headers=admin_headers)
    data = resp.json()
    assert data["storage"]["runner_output_bytes"] == expected_runner_bytes


# ---------------------------------------------------------------------------
# Sandbox purge
# ---------------------------------------------------------------------------


async def test_sandbox_purge(client: AsyncClient, admin_token: str):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    with patch("app.services.repo_runner.purge_stale_sandboxes", return_value=3):
        resp = await client.post("/api/admin/runner/sandboxes/purge?max_age_hours=1", headers=admin_headers)
        assert resp.status_code == 200
        assert resp.json()["sandboxes_removed"] == 3
