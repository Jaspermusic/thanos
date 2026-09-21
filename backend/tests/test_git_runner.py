"""Tests for the git-backed script runner.

Split in two halves:

- **unit tests** over `services/repo_runner.py`, which is the security
  surface: path containment, URL validation, environment scrubbing,
  redaction, runtime detection, sandbox teardown.
- **integration tests** over `/api/git`, covering ownership/sharing and
  an end-to-end run against a throwaway local repository.

The end-to-end test clones from a real `git init` on disk rather than a
mock, because the interesting failures in this feature (a ref that
doesn't exist, an entry path outside the checkout, a symlink escape) are
properties of a real working copy.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from httpx import AsyncClient

from app.services import repo_runner

# No module-level asyncio mark: this file deliberately mixes sync unit
# tests over the sandbox helpers with async API tests, and pytest-asyncio
# runs in "auto" mode, so the async ones are picked up without it.

GIT = shutil.which("git")
requires_git = pytest.mark.skipif(GIT is None, reason="git is not installed")


# ---------------------------------------------------------------------------
# URL validation
# ---------------------------------------------------------------------------


def test_ssh_and_credential_urls_are_rejected():
    """SSH would authenticate as the *server's* key rather than the
    requesting user's PAT, silently bypassing the per-user access model."""
    for url in (
        "git@github.com:acme/tools.git",
        "ssh://git@github.com/acme/tools.git",
        "https://user:token@github.com/acme/tools.git",
        "file:///etc",
        "/etc/passwd",
    ):
        with pytest.raises(repo_runner.RepoRunError):
            repo_runner.normalise_clone_url(url)


def test_https_urls_are_accepted_and_host_extracted():
    url = repo_runner.normalise_clone_url("https://github.com/acme/tools.git")
    assert url.startswith("https://")
    assert repo_runner.repo_host(url) == "github.com"


# ---------------------------------------------------------------------------
# Path containment
# ---------------------------------------------------------------------------


def test_entry_path_traversal_is_refused(tmp_path: Path):
    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    (repo / "sub" / "ok.py").write_text("print('hi')")
    (tmp_path / "secret.txt").write_text("token")

    assert repo_runner.resolve_entry_file(repo, "sub/ok.py").name == "ok.py"

    for bad in ("../secret.txt", "sub/../../secret.txt", "/etc/passwd"):
        with pytest.raises(repo_runner.RepoRunError):
            repo_runner.resolve_entry_file(repo, bad)


def test_entry_path_symlink_escape_is_refused(tmp_path: Path):
    """A textual check alone is not enough: this path contains no '..' at
    all, and only resolving the link reveals it leaves the repo."""
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("print('escaped')")
    os.symlink(outside, repo / "link.py")

    with pytest.raises(repo_runner.RepoRunError):
        repo_runner.resolve_entry_file(repo, "link.py")


def test_missing_entry_file_is_reported_clearly(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(repo_runner.RepoRunError) as exc:
        repo_runner.resolve_entry_file(repo, "nope.py")
    assert "nope.py" in str(exc.value)


# ---------------------------------------------------------------------------
# Environment scrubbing
# ---------------------------------------------------------------------------


def test_environment_excludes_server_secrets(tmp_path: Path, monkeypatch):
    """The allowlist must hold even for variables added to the server's own
    environment later - that is the whole reason it is an allowlist."""
    monkeypatch.setenv("THANOS_SECRET_KEY", "super-secret")
    monkeypatch.setenv("THANOS_DATABASE_URL", "sqlite+aiosqlite:///real.db")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    monkeypatch.setenv("SOME_FUTURE_SECRET", "nope")

    sandbox = repo_runner.create_sandbox("env-test")
    try:
        env = repo_runner.build_environment(sandbox)
        for leaked in ("THANOS_SECRET_KEY", "THANOS_DATABASE_URL", "AWS_SECRET_ACCESS_KEY", "SOME_FUTURE_SECRET"):
            assert leaked not in env
        assert env["PATH"]
        # Every writable location must point inside the sandbox, or a run
        # could scribble into the real home/tmp of the server account.
        for key in ("HOME", "TMPDIR", "XDG_CACHE_HOME"):
            assert str(sandbox.root) in env[key]
    finally:
        sandbox.cleanup()


def test_sandbox_cleanup_removes_everything():
    sandbox = repo_runner.create_sandbox("cleanup-test")
    (sandbox.home / "junk").write_text("x")
    assert sandbox.root.exists()
    sandbox.cleanup()
    assert not sandbox.root.exists()


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


def test_redact_removes_the_token_everywhere_it_appears():
    token = "ghp_supersecrettoken1234"
    line = f"fatal: could not read from https://{token}@github.com/acme/tools.git"
    cleaned = repo_runner.redact(line, (token,))
    assert token not in cleaned
    assert "github.com/acme/tools.git" in cleaned


def test_redact_is_safe_with_no_secrets():
    assert repo_runner.redact("plain line", ()) == "plain line"


# ---------------------------------------------------------------------------
# Execution model
# ---------------------------------------------------------------------------


def test_every_script_runs_under_bash():
    """Thanos used to sniff the runtime from the extension or shebang and
    keep a registry of interpreters. That is gone: every entry point is
    handed to bash, and a script that wants python, go or node installs
    and invokes it itself. This test pins the single remaining fact."""
    assert repo_runner.SHELL_COMMAND == ("bash",)


def test_no_runtime_detection_survives():
    """A stale caller reaching for the old API should fail loudly at
    import time rather than silently doing something else."""
    for gone in ("detect_runtime", "RUNTIMES", "Runtime", "missing_runtime_binary"):
        assert not hasattr(repo_runner, gone), gone


# ---------------------------------------------------------------------------
# API: credentials
# ---------------------------------------------------------------------------


async def test_token_is_never_returned(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    token = "ghp_abcdefghijklmnop1234"

    saved = await client.put(
        "/api/git/credentials",
        json={"token": token, "host": "github.com", "label": "work"},
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["configured"] is True
    assert body["hint"] == token[-4:]
    assert token not in saved.text

    listed = await client.get("/api/git/credentials", headers=headers)
    assert listed.status_code == 200
    assert token not in listed.text
    assert listed.json()[0]["hint"] == token[-4:]


async def test_token_with_whitespace_is_rejected(client: AsyncClient, admin_token: str):
    """A truncated paste is the single most common cause of a token that
    'looks right' but fails - say so at save time, not at clone time."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.put("/api/git/credentials", json={"token": "gh p_abc"}, headers=headers)
    assert resp.status_code == 422


async def test_credential_delete(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    await client.put("/api/git/credentials", json={"token": "ghp_zzzz1111"}, headers=headers)
    resp = await client.delete("/api/git/credentials/github.com", headers=headers)
    assert resp.status_code == 204
    assert await (await client.get("/api/git/credentials", headers=headers)).aread() is not None
    assert (await client.get("/api/git/credentials", headers=headers)).json() == []


# ---------------------------------------------------------------------------
# API: repos and scripts
# ---------------------------------------------------------------------------


async def test_repos_require_auth(client: AsyncClient):
    assert (await client.get("/api/git/repos")).status_code == 401


async def test_repo_crud_and_ssh_rejection(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}

    bad = await client.post(
        "/api/git/repos",
        json={"name": "tools", "url": "git@github.com:acme/tools.git"},
        headers=headers,
    )
    assert bad.status_code == 422

    created = await client.post(
        "/api/git/repos",
        json={"name": "tools", "url": "https://github.com/acme/tools.git", "default_ref": "main"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    repo = created.json()
    assert repo["script_count"] == 0
    assert repo["is_owner"] is True

    patched = await client.patch(
        f"/api/git/repos/{repo['id']}",
        json={"description": "shared tooling"},
        headers=headers,
    )
    assert patched.status_code == 200
    assert patched.json()["description"] == "shared tooling"

    assert (await client.delete(f"/api/git/repos/{repo['id']}", headers=headers)).status_code == 204
    assert (await client.get("/api/git/repos", headers=headers)).json() == []


async def test_personal_repo_is_invisible_to_another_user(client: AsyncClient, admin_token: str):
    """A personal repo must 404 - not 403 - for someone else, so its very
    existence isn't discoverable by probing ids."""
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    created = await client.post(
        "/api/git/repos",
        json={"name": "private", "url": "https://github.com/acme/private.git"},
        headers=admin_headers,
    )
    repo_id = created.json()["id"]

    await client.post(
        "/api/auth/users",
        json={"username": "otheruser", "password": "Str0ngPassw0rd!", "email": "o@x.com"},
        headers=admin_headers,
    )
    login = await client.post(
        "/api/auth/login",
        data={"username": "otheruser", "password": "Str0ngPassw0rd!"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    other = {"Authorization": f"Bearer {login.json()['access_token']}"}

    assert (await client.get("/api/git/repos", headers=other)).json() == []
    assert (await client.patch(f"/api/git/repos/{repo_id}", json={"name": "x"}, headers=other)).status_code == 404
    assert (await client.delete(f"/api/git/repos/{repo_id}", headers=other)).status_code == 404


async def test_script_entry_path_traversal_is_refused(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    repo = (
        await client.post(
            "/api/git/repos",
            json={"name": "tools", "url": "https://github.com/acme/tools.git"},
            headers=headers,
        )
    ).json()

    for bad_path in ("../../etc/passwd", ".git/config"):
        resp = await client.post(
            "/api/git/scripts",
            json={"repo_id": repo["id"], "name": "bad", "entry_path": bad_path},
            headers=headers,
        )
        assert resp.status_code == 422, bad_path

    ok = await client.post(
        "/api/git/scripts",
        json={"repo_id": repo["id"], "name": "deploy", "entry_path": "scripts/deploy.py", "ref": "main"},
        headers=headers,
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["effective_ref"] == "main"


async def test_ref_starting_with_dash_is_rejected(client: AsyncClient, admin_token: str):
    """argv separation stops shell injection but not git's own option
    parsing - a leading '-' is the one thing it cannot defend against."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.post(
        "/api/git/repos",
        json={"name": "tools", "url": "https://github.com/acme/tools.git", "default_ref": "--upload-pack=evil"},
        headers=headers,
    )
    assert resp.status_code == 422


async def test_the_runtimes_endpoint_is_gone(client: AsyncClient, admin_token: str):
    """It described a choice users no longer have; leaving it serving a
    stale list would be worse than removing it."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    assert (await client.get("/api/git/runtimes", headers=headers)).status_code == 404


# ---------------------------------------------------------------------------
# End-to-end run against a real local repository
# ---------------------------------------------------------------------------


def _make_local_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "hello.sh").write_text(
        "#!/bin/bash\n"
        "set -e\n"
        "# [STAGE] Greet\n"
        'echo "hello from repo $*"\n'
        "# [STAGE] Verify\n"
        'echo "still here in $(basename "$0")"\n'
    )
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    subprocess.run([GIT, "init", "-q", "-b", "main"], cwd=path, check=True, env=env)
    subprocess.run([GIT, "add", "."], cwd=path, check=True, env=env)
    subprocess.run([GIT, "commit", "-q", "-m", "init"], cwd=path, check=True, env=env)


@requires_git
async def test_end_to_end_run(client: AsyncClient, admin_token: str, tmp_path: Path, monkeypatch):
    """Clone a real repo and run a real script, all the way through the
    same run lifecycle the built-in runner uses."""
    from app.services import repo_runner as rr
    from app.services import script_runner

    origin = tmp_path / "origin"
    _make_local_repo(origin)

    # The API refuses non-https URLs by design, so the local path is
    # injected past that check - the point of this test is the run
    # pipeline, not the URL validator (covered above).
    monkeypatch.setattr(rr, "normalise_clone_url", lambda url: url)

    headers = {"Authorization": f"Bearer {admin_token}"}
    repo = (
        await client.post(
            "/api/git/repos",
            json={"name": "local", "url": "https://github.com/acme/local.git", "default_ref": "main"},
            headers=headers,
        )
    ).json()

    # Point the stored URL at the real local repository.
    from sqlalchemy import update

    from app.database import SessionLocal
    from app.models.git import GitRepo

    async with SessionLocal() as db:
        await db.execute(update(GitRepo).where(GitRepo.id == repo["id"]).values(url=str(origin)))
        await db.commit()

    script = (
        await client.post(
            "/api/git/scripts",
            json={
                "repo_id": repo["id"],
                "name": "hello",
                "entry_path": "hello.sh",
                "args": "alpha",
            },
            headers=headers,
        )
    ).json()

    run = await client.post(f"/api/git/scripts/{script['id']}/run", json={"args": ["beta"]}, headers=headers)
    assert run.status_code == 200, run.text
    body = run.json()
    run_id = body["run_id"]
    # No PAT saved, so the user is warned - but the run still proceeds.
    assert body["warning"] and "token" in body["warning"].lower()

    for _ in range(300):
        status = script_runner.get_status(run_id)
        if status and not status["running"]:
            break
        await asyncio.sleep(0.1)
    else:
        pytest.fail("run did not finish in time")

    backlog, _q = script_runner.subscribe(run_id)
    output = "\n".join(backlog)
    assert status["success"] is True, output
    assert "hello from repo alpha beta" in output, output
    # $0 still points at the checked-out file even though Thanos rewrote
    # the stage comments in place - `cd "$(dirname "$0")"` is far too
    # common an idiom to break.
    assert "still here in hello.sh" in output, output

    # Stages were detected, announced in the log, and none of the internal
    # markers leaked into it.
    assert "Setup" in output and "Greet" in output and "Verify" in output, output
    assert "__thanos_stage" not in output.lower(), output

    # The sandbox must be gone regardless of outcome.
    assert not (rr.sandbox_root() / run_id).exists()


@requires_git
async def test_run_of_missing_entry_path_fails_cleanly(
    client: AsyncClient, admin_token: str, tmp_path: Path, monkeypatch
):
    """A bad entry path must fail the run with an explanation, not raise
    out of the background task and leave it stuck 'running' forever."""
    from app.services import repo_runner as rr
    from app.services import script_runner

    origin = tmp_path / "origin2"
    _make_local_repo(origin)
    monkeypatch.setattr(rr, "normalise_clone_url", lambda url: url)

    headers = {"Authorization": f"Bearer {admin_token}"}
    repo = (
        await client.post(
            "/api/git/repos",
            json={"name": "local2", "url": "https://github.com/acme/local2.git", "default_ref": "main"},
            headers=headers,
        )
    ).json()

    from sqlalchemy import update

    from app.database import SessionLocal
    from app.models.git import GitRepo

    async with SessionLocal() as db:
        await db.execute(update(GitRepo).where(GitRepo.id == repo["id"]).values(url=str(origin)))
        await db.commit()

    script = (
        await client.post(
            "/api/git/scripts",
            json={"repo_id": repo["id"], "name": "ghost", "entry_path": "not_here.sh"},
            headers=headers,
        )
    ).json()

    run_id = (await client.post(f"/api/git/scripts/{script['id']}/run", json={}, headers=headers)).json()["run_id"]

    for _ in range(300):
        status = script_runner.get_status(run_id)
        if status and not status["running"]:
            break
        await asyncio.sleep(0.1)
    else:
        pytest.fail("run did not finish in time")

    assert status["success"] is False
    backlog, _q = script_runner.subscribe(run_id)
    assert "not_here.sh" in "\n".join(backlog)
    assert not (rr.sandbox_root() / run_id).exists()


async def test_disabled_script_cannot_run(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    repo = (
        await client.post(
            "/api/git/repos",
            json={"name": "tools", "url": "https://github.com/acme/tools.git"},
            headers=headers,
        )
    ).json()
    script = (
        await client.post(
            "/api/git/scripts",
            json={"repo_id": repo["id"], "name": "off", "entry_path": "a.py", "is_enabled": False},
            headers=headers,
        )
    ).json()
    resp = await client.post(f"/api/git/scripts/{script['id']}/run", json={}, headers=headers)
    assert resp.status_code == 409


# ---------------------------------------------------------------------------
# Flow: the cached shape of a script, refreshed without running it
# ---------------------------------------------------------------------------


def _make_unstaged_repo(path: Path) -> None:
    """A perfectly ordinary script that has never heard of `# [STAGE]`."""
    import subprocess

    path.mkdir(parents=True, exist_ok=True)
    (path / "plain.sh").write_text("#!/bin/bash\necho hi\n")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    subprocess.run([GIT, "init", "-q", "-b", "main"], cwd=path, check=True, env=env)
    subprocess.run([GIT, "add", "."], cwd=path, check=True, env=env)
    subprocess.run([GIT, "commit", "-q", "-m", "init"], cwd=path, check=True, env=env)


async def _local_repo_and_script(client: AsyncClient, headers: dict, origin: Path, entry: str = "hello.sh") -> dict:
    """Register a repo pointing at a real on-disk git repository, plus one
    script inside it. Shared by the flow tests below."""
    from sqlalchemy import update

    from app.database import SessionLocal
    from app.models.git import GitRepo

    repo = (
        await client.post(
            "/api/git/repos",
            json={"name": f"flow-{entry}", "url": "https://github.com/acme/flow.git", "default_ref": "main"},
            headers=headers,
        )
    ).json()
    async with SessionLocal() as db:
        await db.execute(update(GitRepo).where(GitRepo.id == repo["id"]).values(url=str(origin)))
        await db.commit()
    return (
        await client.post(
            "/api/git/scripts",
            json={"repo_id": repo["id"], "name": f"s-{entry}", "entry_path": entry},
            headers=headers,
        )
    ).json()


@requires_git
async def test_flow_can_be_read_without_running_the_script(
    client: AsyncClient, admin_token: str, tmp_path: Path, monkeypatch
):
    """The whole point of storing the flow rather than the script: a user
    can see what a script will do before trusting it with production."""
    from app.services import repo_runner as rr

    origin = tmp_path / "origin"
    _make_local_repo(origin)
    monkeypatch.setattr(rr, "normalise_clone_url", lambda url: url)
    headers = {"Authorization": f"Bearer {admin_token}"}

    script = await _local_repo_and_script(client, headers, origin)
    # Nothing has run yet, so there is nothing cached. `flow_updated_at`
    # is the "never read" signal - an empty list on its own could just as
    # easily mean a script with no stages.
    assert script["flow"] == []
    assert script["flow_updated_at"] is None

    resp = await client.post(f"/api/git/scripts/{script['id']}/flow", json={}, headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["stages"] == ["Greet", "Verify"]
    assert body["ref"] == "main"
    assert body["updated_at"]

    # ...and it is now cached on the script itself, so the next page load
    # costs nothing.
    listed = (await client.get("/api/git/scripts", headers=headers)).json()
    cached = next(s for s in listed if s["id"] == script["id"])
    assert cached["flow"] == ["Greet", "Verify"]


@requires_git
async def test_a_script_with_no_stage_comments_still_has_a_flow(
    client: AsyncClient, admin_token: str, tmp_path: Path, monkeypatch
):
    """Staging must be opt-in without being all-or-nothing: an ordinary
    script that never heard of `# [STAGE]` still reports one stage rather
    than an empty pipeline that looks broken."""
    from app.services import repo_runner as rr

    origin = tmp_path / "plain"
    _make_unstaged_repo(origin)
    monkeypatch.setattr(rr, "normalise_clone_url", lambda url: url)
    headers = {"Authorization": f"Bearer {admin_token}"}
    script = await _local_repo_and_script(client, headers, origin, entry="plain.sh")

    body = (await client.post(f"/api/git/scripts/{script['id']}/flow", json={}, headers=headers)).json()
    assert body["stages"] == ["Script"]


@requires_git
async def test_flow_refresh_reports_a_bad_entry_path_instead_of_failing_silently(
    client: AsyncClient, admin_token: str, tmp_path: Path, monkeypatch
):
    from app.services import repo_runner as rr

    origin = tmp_path / "origin"
    _make_local_repo(origin)
    monkeypatch.setattr(rr, "normalise_clone_url", lambda url: url)
    headers = {"Authorization": f"Bearer {admin_token}"}

    script = await _local_repo_and_script(client, headers, origin, entry="nope.sh")
    resp = await client.post(f"/api/git/scripts/{script['id']}/flow", json={}, headers=headers)
    assert resp.status_code == 422
    assert "nope.sh" in resp.text


async def test_another_user_cannot_refresh_a_private_scripts_flow(client: AsyncClient, admin_token: str):
    """The flow reveals a script's internal structure, so it inherits the
    same 404-not-403 treatment as every other read of a personal script."""
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    repo = (
        await client.post(
            "/api/git/repos",
            json={"name": "secretive", "url": "https://github.com/acme/secretive.git"},
            headers=admin_headers,
        )
    ).json()
    script = (
        await client.post(
            "/api/git/scripts",
            json={"repo_id": repo["id"], "name": "hidden", "entry_path": "a.sh"},
            headers=admin_headers,
        )
    ).json()

    await client.post(
        "/api/auth/users",
        json={"username": "flowpeeker", "password": "Str0ngPassw0rd!", "email": "f@x.com"},
        headers=admin_headers,
    )
    login = await client.post(
        "/api/auth/login",
        data={"username": "flowpeeker", "password": "Str0ngPassw0rd!"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    other = {"Authorization": f"Bearer {login.json()['access_token']}"}

    resp = await client.post(f"/api/git/scripts/{script['id']}/flow", json={}, headers=other)
    assert resp.status_code == 404
