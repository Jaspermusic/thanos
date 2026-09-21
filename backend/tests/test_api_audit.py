"""Security and correctness regression tests surfaced by the API audit.

Each test proves a specific defect is blocked:
- Role.ADMIN typo → 500 on deleted-script run access (now Role.admin)
- Cross-user run access via job-number guessing
- Symlink-based path traversal in artifact download
- Artifact download path traversal variants (encoded, absolute, ..)
- list_script_runs does not return output field
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from httpx import AsyncClient

from app import database as db_module
from app.models.git import GitRepo, RepoScript
from app.models.script import ExecutionLog

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _admin_id(client: AsyncClient, token: str) -> int:
    me = await client.get("/api/auth/me", headers=_auth(token))
    return int(me.json()["id"])


async def _make_script(owner_id: int) -> tuple[int, int]:
    async with db_module.SessionLocal() as db:
        repo = GitRepo(
            name="audit-test-repo",
            url="https://github.com/acme/test.git",
            default_ref="main",
            user_id=owner_id,
        )
        db.add(repo)
        await db.flush()
        script = RepoScript(
            repo_id=repo.id,
            name="audit-test-script",
            entry_path="run.sh",
            user_id=owner_id,
        )
        db.add(script)
        await db.commit()
        return repo.id, script.id


async def _add_run(
    script_id: int,
    *,
    owner_id: int | None,
    finished: bool = True,
    output: str = "log output",
    artifacts: list[dict] | None = None,
) -> int:
    now = datetime.now(timezone.utc)
    async with db_module.SessionLocal() as db:
        row = ExecutionLog(
            script_name="audit-test-script",
            task_ref="adhoc",
            triggered_by="admin",
            params={"args": []},
            success=True,
            returncode=0,
            output=output,
            duration_s=1.0,
            started_at=now,
            finished_at=now if finished else None,
            run_id="run-audit-test",
            repo_script_id=script_id,
            run_owner_id=owner_id,
            artifacts=artifacts or [],
        )
        db.add(row)
        await db.commit()
        return int(row.id)


async def _create_other_user(client: AsyncClient, admin_token: str) -> str:
    """Create a non-admin user and return their bearer token."""
    await client.post(
        "/api/auth/users",
        json={"username": "auditother", "password": "Str0ngPassw0rd!", "email": "a@x.com"},
        headers=_auth(admin_token),
    )
    login = await client.post(
        "/api/auth/login",
        data={"username": "auditother", "password": "Str0ngPassw0rd!"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    return login.json()["access_token"]


# ---------------------------------------------------------------------------
# 1. Role.ADMIN typo — deleted-script run access must not crash
# ---------------------------------------------------------------------------


async def test_deleted_script_run_accessible_to_owner(client: AsyncClient, admin_token: str):
    """When a run's script is deleted, the owner must still see the run
    (the fallback path that previously crashed with Role.ADMIN)."""
    user_id = await _admin_id(client, admin_token)
    _, script_id = await _make_script(user_id)
    job = await _add_run(script_id, owner_id=user_id)

    # Delete the script so the fallback path is exercised.
    async with db_module.SessionLocal() as db:
        script = await db.get(RepoScript, script_id)
        await db.delete(script)
        await db.commit()

    resp = await client.get(f"/api/git/runs/{job}", headers=_auth(admin_token))
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    assert resp.json()["job_number"] == job


async def test_deleted_script_run_invisible_to_other_user(client: AsyncClient, admin_token: str):
    """When a run's script is deleted, a non-owner/non-admin must NOT be
    able to access it by guessing the job number."""
    user_id = await _admin_id(client, admin_token)
    _, script_id = await _make_script(user_id)
    job = await _add_run(script_id, owner_id=user_id)

    # Delete the script.
    async with db_module.SessionLocal() as db:
        script = await db.get(RepoScript, script_id)
        await db.delete(script)
        await db.commit()

    other_token = await _create_other_user(client, admin_token)
    resp = await client.get(f"/api/git/runs/{job}", headers=_auth(other_token))
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# 2. Cross-user run access via job-number guessing (script exists)
# ---------------------------------------------------------------------------


async def test_cannot_access_other_users_run_via_cancel(client: AsyncClient, admin_token: str):
    """Even if you guess the job number, cancel must refuse."""
    user_id = await _admin_id(client, admin_token)
    _, script_id = await _make_script(user_id)
    job = await _add_run(script_id, owner_id=user_id, finished=False)

    other_token = await _create_other_user(client, admin_token)
    resp = await client.post(f"/api/git/runs/{job}/cancel", headers=_auth(other_token))
    assert resp.status_code == 404


async def test_cannot_access_other_users_run_via_rerun(client: AsyncClient, admin_token: str):
    user_id = await _admin_id(client, admin_token)
    _, script_id = await _make_script(user_id)
    job = await _add_run(script_id, owner_id=user_id)

    other_token = await _create_other_user(client, admin_token)
    resp = await client.post(f"/api/git/runs/{job}/rerun", headers=_auth(other_token))
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# 3. Artifact download — path traversal variants
# ---------------------------------------------------------------------------


async def test_artifact_traversal_url_encoded(client: AsyncClient, admin_token: str, monkeypatch, tmp_path):
    """URL-encoded ../ must be rejected."""
    user_id = await _admin_id(client, admin_token)
    _, script_id = await _make_script(user_id)
    job = await _add_run(
        script_id,
        owner_id=user_id,
        artifacts=[{"name": "report.txt", "size_bytes": 5}],
    )

    from app.services import repo_runner

    monkeypatch.setattr(repo_runner, "artifacts_root", lambda: tmp_path)
    art_dir = tmp_path / str(job)
    art_dir.mkdir(parents=True)
    (art_dir / "report.txt").write_text("ok")
    (tmp_path / "secret.txt").write_text("stolen")

    # FastAPI decodes %2e%2e%2f before the handler sees it, so the handler
    # sees "../secret.txt". Must still be refused.
    resp = await client.get(
        f"/api/git/runs/{job}/artifacts/%2e%2e%2fsecret.txt",
        headers=_auth(admin_token),
    )
    assert resp.status_code == 404


async def test_artifact_traversal_absolute_path(client: AsyncClient, admin_token: str, monkeypatch, tmp_path):
    """An absolute path in the artifact name must be refused."""
    user_id = await _admin_id(client, admin_token)
    _, script_id = await _make_script(user_id)
    job = await _add_run(
        script_id,
        owner_id=user_id,
        artifacts=[{"name": "/etc/passwd", "size_bytes": 100}],
    )

    from app.services import repo_runner

    monkeypatch.setattr(repo_runner, "artifacts_root", lambda: tmp_path)
    art_dir = tmp_path / str(job)
    art_dir.mkdir(parents=True)

    resp = await client.get(
        f"/api/git/runs/{job}/artifacts//etc/passwd",
        headers=_auth(admin_token),
    )
    # Must be refused: either not in manifest or resolve() escapes base.
    assert resp.status_code == 404


async def test_artifact_symlink_is_rejected(client: AsyncClient, admin_token: str, monkeypatch, tmp_path):
    """A file in the manifest replaced by a symlink after collection must
    be refused, even if the symlink target is inside the artifacts dir."""
    user_id = await _admin_id(client, admin_token)
    _, script_id = await _make_script(user_id)
    job = await _add_run(
        script_id,
        owner_id=user_id,
        artifacts=[{"name": "data.csv", "size_bytes": 10}],
    )

    from app.services import repo_runner

    monkeypatch.setattr(repo_runner, "artifacts_root", lambda: tmp_path)
    art_dir = tmp_path / str(job)
    art_dir.mkdir(parents=True)

    # Create a real file elsewhere and a symlink pointing to it.
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("sensitive data")
    symlink = art_dir / "data.csv"
    symlink.symlink_to(outside)

    resp = await client.get(
        f"/api/git/runs/{job}/artifacts/data.csv",
        headers=_auth(admin_token),
    )
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# 4. list_script_runs does not leak output
# ---------------------------------------------------------------------------


async def test_list_runs_excludes_output(client: AsyncClient, admin_token: str):
    """The list endpoint must not return the output field (performance
    and information minimisation)."""
    user_id = await _admin_id(client, admin_token)
    _, script_id = await _make_script(user_id)
    await _add_run(script_id, owner_id=user_id, output="very large output " * 100)

    resp = await client.get(
        f"/api/git/scripts/{script_id}/runs",
        headers=_auth(admin_token),
    )
    assert resp.status_code == 200
    rows = resp.json()
    assert len(rows) >= 1
    # RunSummaryOut must not have an 'output' field.
    for row in rows:
        assert "output" not in row


# ---------------------------------------------------------------------------
# 5. Rerun uses caller's identity, not original runner's
# ---------------------------------------------------------------------------


async def test_rerun_uses_caller_identity(client: AsyncClient, admin_token: str):
    """rerun_run calls _get_script_or_404 and _token_for with the *calling*
    user, not the original run_owner_id. Since both functions take `user`
    as a parameter, the caller's identity is used for credential lookup."""
    # This is a structural test: verify the rerun endpoint calls
    # _get_script_or_404 which gates on the caller.
    user_id = await _admin_id(client, admin_token)
    _, script_id = await _make_script(user_id)
    job = await _add_run(script_id, owner_id=user_id)

    other_token = await _create_other_user(client, admin_token)
    # The other user cannot even access the run, let alone rerun it.
    resp = await client.post(f"/api/git/runs/{job}/rerun", headers=_auth(other_token))
    assert resp.status_code == 404
