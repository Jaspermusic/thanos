"""Tests for run secrets and the per-run virtualenv.

The secrets half is the security-critical one and is written around a
single question: can a value ever come back out? Every path that could
possibly return one - the list endpoint, the detail after an update, the
audit log, and above all the run's own output - is asserted against.

The virtualenv half is about isolation rather than secrecy: an install
performed by a run must land inside the sandbox and be gone afterwards.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from httpx import AsyncClient

from app.services import repo_runner, secrets

BEARER = "Bearer"


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"{BEARER} {token}"}


async def make_user(client: AsyncClient, admin_token: str, username: str) -> str:
    """Create a second account and return its access token."""
    await client.post(
        "/api/auth/users",
        json={"username": username, "password": "Str0ngPassw0rd!", "email": f"{username}@x.com"},
        headers=auth(admin_token),
    )
    login = await client.post(
        "/api/auth/login",
        data={"username": username, "password": "Str0ngPassw0rd!"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    return login.json()["access_token"]


# ---------------------------------------------------------------------------
# Encryption
# ---------------------------------------------------------------------------


def test_user_secret_roundtrips_and_uses_a_distinct_key():
    """A user secret must not be decryptable with the PAT key, and vice
    versa - otherwise a bug that confuses the two ciphertext types would
    silently succeed instead of failing closed."""
    secrets.reset_key_cache()
    plaintext = "super-secret-value-1234"

    blob = secrets.encrypt_user_secret(plaintext)
    assert blob != plaintext
    assert secrets.decrypt_user_secret(blob) == plaintext

    assert secrets.decrypt(blob) is None
    assert secrets.decrypt_user_secret(secrets.encrypt(plaintext)) is None


def test_unreadable_secret_returns_none_rather_than_raising():
    assert secrets.decrypt_user_secret("not-a-fernet-token") is None
    assert secrets.decrypt_user_secret("") is None


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


def test_secret_value_is_redacted_from_output():
    line = "connecting with password hunter2hunter2 now"
    assert "hunter2hunter2" not in repo_runner.redact(line, ("hunter2hunter2",))


def test_multiline_secret_is_redacted_line_by_line():
    """A PEM key is one secret, but output is redacted a line at a time,
    so without per-line expansion the key would leak in full one line at
    a time - the single most dangerous gap in a naive implementation."""
    key = "-----BEGIN KEY-----\nAAAABBBBCCCC\nDDDDEEEEFFFF\n-----END KEY-----"
    fragments = repo_runner.expand_secret_values((key,))
    assert "AAAABBBBCCCC" in fragments
    assert "DDDDEEEEFFFF" in fragments

    for line in key.split("\n"):
        assert line not in repo_runner.redact(line, (key,))


def test_longer_secrets_are_redacted_first():
    """Redacting a short secret first can punch a hole in a longer one and
    leave the rest of it readable."""
    fragments = repo_runner.expand_secret_values(("abcd", "abcdefghij"))
    assert fragments[0] == "abcdefghij"
    assert repo_runner.redact("value=abcdefghij", ("abcd", "abcdefghij")) == "value=***redacted***"


def test_values_too_short_to_redact_are_dropped():
    """They match too much ordinary text to be usable, which is exactly why
    the schema refuses to store one that short."""
    assert repo_runner.expand_secret_values(("ab", "")) == ()


# ---------------------------------------------------------------------------
# Secret name validation
# ---------------------------------------------------------------------------


async def test_reserved_and_malformed_secret_names_are_refused(client: AsyncClient, admin_token: str):
    headers = auth(admin_token)
    # Note `lower_case` is absent: names are upper-cased, not rejected, so
    # someone typing `deploy_token` gets what they meant.
    for name in ("PATH", "LD_PRELOAD", "PYTHONPATH", "THANOS_RUN", "9LIVES", "HAS SPACE", "HAS-DASH", ""):
        resp = await client.post(
            "/api/git/secrets",
            json={"name": name, "value": "a-long-enough-value"},
            headers=headers,
        )
        assert resp.status_code == 422, f"{name!r} should have been rejected"


async def test_secret_name_is_upper_cased(client: AsyncClient, admin_token: str):
    resp = await client.post(
        "/api/git/secrets",
        json={"name": "  deploy_token ", "value": "a-long-enough-value"},
        headers=auth(admin_token),
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["name"] == "DEPLOY_TOKEN"


async def test_secret_too_short_to_redact_is_refused(client: AsyncClient, admin_token: str):
    resp = await client.post(
        "/api/git/secrets",
        json={"name": "TINY", "value": "ab"},
        headers=auth(admin_token),
    )
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# The value never comes back
# ---------------------------------------------------------------------------


async def test_secret_value_is_never_returned(client: AsyncClient, admin_token: str):
    headers = auth(admin_token)
    value = "top-secret-deploy-token-9999"
    created = await client.post(
        "/api/git/secrets",
        json={"name": "DEPLOY_TOKEN", "value": value, "description": "prod deploys"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert value not in created.text
    assert "value" not in body
    assert body["hint"] == value[-4:]
    assert body["value_length"] == len(value)

    listed = await client.get("/api/git/secrets", headers=headers)
    assert value not in listed.text

    patched = await client.patch(
        f"/api/git/secrets/{body['id']}",
        json={"value": "a-brand-new-secret-value"},
        headers=headers,
    )
    assert patched.status_code == 200
    assert "a-brand-new-secret-value" not in patched.text
    assert patched.json()["hint"] == "alue"


async def test_secret_value_never_reaches_the_audit_log(client: AsyncClient, admin_token: str):
    """The audit log is readable by every admin, so a value leaking into a
    `detail` blob would be a quiet, broad disclosure."""
    headers = auth(admin_token)
    value = "audit-leak-canary-value-42"
    await client.post("/api/git/secrets", json={"name": "CANARY", "value": value}, headers=headers)

    logs = await client.get("/api/audit?limit=50", headers=headers)
    assert logs.status_code == 200
    assert value not in logs.text


# ---------------------------------------------------------------------------
# Access control
# ---------------------------------------------------------------------------


async def test_personal_secret_is_invisible_to_everyone_else(client: AsyncClient, admin_token: str):
    created = await client.post(
        "/api/git/secrets",
        json={"name": "PRIVATE_KEY_A", "value": "a-long-enough-value"},
        headers=auth(admin_token),
    )
    secret_id = created.json()["id"]

    other = auth(await make_user(client, admin_token, "secretless"))
    assert (await client.get("/api/git/secrets", headers=other)).json() == []
    # 404 not 403, so the response does not confirm the id exists.
    assert (
        await client.patch(f"/api/git/secrets/{secret_id}", json={"description": "x"}, headers=other)
    ).status_code == 404
    assert (await client.delete(f"/api/git/secrets/{secret_id}", headers=other)).status_code == 404


async def test_team_secret_needs_edit_access_to_share(client: AsyncClient, admin_token: str, team_id: int):
    """A viewer must not be able to push a secret into a team's shared
    space. Every user is a viewer of every team in this app, so if viewer
    were enough this would be a company-wide write."""
    viewer = auth(await make_user(client, admin_token, "justaviewer"))
    resp = await client.post(
        "/api/git/secrets",
        json={"name": "TEAM_TOKEN", "value": "a-long-enough-value", "team_id": team_id},
        headers=viewer,
    )
    assert resp.status_code in (403, 404)


async def test_team_viewer_cannot_see_a_team_secret(client: AsyncClient, admin_token: str, team_id: int):
    created = await client.post(
        "/api/git/secrets",
        json={"name": "TEAM_TOKEN", "value": "a-long-enough-value", "team_id": team_id},
        headers=auth(admin_token),
    )
    assert created.status_code == 201, created.text

    viewer = auth(await make_user(client, admin_token, "teamviewer"))
    assert (await client.get("/api/git/secrets", headers=viewer)).json() == []


async def test_duplicate_personal_secret_name_is_refused(client: AsyncClient, admin_token: str):
    """SQLite treats NULLs as distinct so the unique constraint does not
    catch this; a duplicate would silently shadow the other at run time."""
    headers = auth(admin_token)
    payload = {"name": "DUPLICATE", "value": "a-long-enough-value"}
    assert (await client.post("/api/git/secrets", json=payload, headers=headers)).status_code == 201
    clash = await client.post("/api/git/secrets", json=payload, headers=headers)
    assert clash.status_code == 409
    assert "already exists" in clash.json()["detail"]


# ---------------------------------------------------------------------------
# Virtualenv
# ---------------------------------------------------------------------------


def test_virtualenv_is_a_plain_opt_in():
    """Now that every script is shell, Thanos cannot guess whether a
    virtualenv is wanted - the script might `pip install`, or might only
    call `curl`. So it is an explicit switch, and anything that is not a
    deliberate "on" costs the user nothing."""
    assert repo_runner.wants_virtualenv("on") is True
    assert repo_runner.wants_virtualenv("off") is False
    # "auto" is a legacy value still sitting in old rows; it must not
    # resurrect the old guessing behaviour.
    assert repo_runner.wants_virtualenv("auto") is False
    assert repo_runner.wants_virtualenv("") is False


def test_environment_ignores_a_venv_that_does_not_exist(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(repo_runner, "sandbox_root", lambda: tmp_path)
    sandbox = repo_runner.create_sandbox("no-venv")
    try:
        env = repo_runner.build_environment(sandbox)
        assert "VIRTUAL_ENV" not in env
    finally:
        sandbox.cleanup()


def test_environment_activates_a_venv_that_does_exist(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(repo_runner, "sandbox_root", lambda: tmp_path)
    sandbox = repo_runner.create_sandbox("with-venv")
    try:
        (sandbox.venv / "bin").mkdir(parents=True)
        env = repo_runner.build_environment(sandbox)
        assert env["VIRTUAL_ENV"] == str(sandbox.venv)
        # Activation is PATH order, exactly as `activate` does it.
        assert env["PATH"].startswith(f"{sandbox.venv}/bin:")
        # PYTHONHOME breaks a venv; `activate` never sets it and neither
        # may we.
        assert "PYTHONHOME" not in env
    finally:
        sandbox.cleanup()


def test_uv_directories_point_inside_the_sandbox(tmp_path: Path, monkeypatch):
    """`uv python install 3.12` downloads a whole interpreter; without
    UV_PYTHON_INSTALL_DIR it lands in the service account's real home and
    survives every run."""
    monkeypatch.setattr(repo_runner, "sandbox_root", lambda: tmp_path)
    sandbox = repo_runner.create_sandbox("uv-dirs")
    try:
        env = repo_runner.build_environment(sandbox)
        for key in ("UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "PIP_CACHE_DIR"):
            assert env[key].startswith(str(sandbox.root)), key
    finally:
        sandbox.cleanup()


@pytest.mark.skipif(
    shutil.which("python3") is None and shutil.which("uv") is None,
    reason="needs python3 or uv to build a virtualenv",
)
async def test_virtualenv_is_created_and_removed_with_the_sandbox(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(repo_runner, "sandbox_root", lambda: tmp_path)
    sandbox = repo_runner.create_sandbox("real-venv")
    lines: list[str] = []
    try:
        assert await repo_runner.ensure_virtualenv(sandbox=sandbox, on_line=lines.append, timeout=180) is True
        assert (sandbox.venv / "bin").is_dir()
        # The whole point: a `pip install` here cannot reach the server's
        # own site-packages.
        assert sandbox.venv.is_relative_to(sandbox.root)
    finally:
        sandbox.cleanup()
    assert not sandbox.venv.exists()


@pytest.mark.skipif(
    shutil.which("python3") is None and shutil.which("uv") is None,
    reason="needs python3 or uv to build a virtualenv",
)
async def test_virtualenv_does_not_inherit_server_site_packages(tmp_path: Path, monkeypatch):
    """Inheriting them would let a user's script import whatever Thanos
    itself depends on, turning this app's dependency upgrades into silent
    breakage of other people's automation."""
    monkeypatch.setattr(repo_runner, "sandbox_root", lambda: tmp_path)
    sandbox = repo_runner.create_sandbox("clean-venv")
    try:
        await repo_runner.ensure_virtualenv(sandbox=sandbox, on_line=lambda _line: None, timeout=180)
        cfg = (sandbox.venv / "pyvenv.cfg").read_text()
        assert "include-system-site-packages = false" in cfg.lower().replace("=false", "= false")
    finally:
        sandbox.cleanup()


# ---------------------------------------------------------------------------
# End-to-end: does the secret actually reach the script, and stay out of the log?
# ---------------------------------------------------------------------------

GIT = shutil.which("git")
requires_git = pytest.mark.skipif(GIT is None, reason="git is not installed")


def _make_secret_repo(path: Path) -> None:
    """A repo whose script prints its secret, which is the worst thing a
    real script could plausibly do - `set -x`, a debug print, a stack
    trace including locals. The redactor has to survive it."""
    import os
    import subprocess

    path.mkdir(parents=True, exist_ok=True)
    (path / "show.sh").write_text(
        '#!/bin/bash\necho "secret is ${MY_SECRET:-MISSING}"\necho "other is ${OTHER_SECRET:-MISSING}"\n'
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


async def _await_run(run_id: str):
    import asyncio

    from app.services import script_runner

    for _ in range(600):
        status = script_runner.get_status(run_id)
        if status and not status["running"]:
            return status
        await asyncio.sleep(0.1)
    pytest.fail("run did not finish in time")


@requires_git
async def test_secret_reaches_the_script_and_is_redacted_from_the_log(
    client: AsyncClient, admin_token: str, tmp_path: Path, monkeypatch
):
    from sqlalchemy import update

    from app.database import SessionLocal
    from app.models.git import GitRepo
    from app.services import repo_runner as rr
    from app.services import script_runner

    headers = auth(admin_token)
    value = "s3cr3t-value-that-must-never-appear"

    created = await client.post(
        "/api/git/secrets",
        json={"name": "MY_SECRET", "value": value},
        headers=headers,
    )
    assert created.status_code == 201, created.text

    origin = tmp_path / "secret-origin"
    _make_secret_repo(origin)
    monkeypatch.setattr(rr, "normalise_clone_url", lambda url: url)

    repo = (
        await client.post(
            "/api/git/repos",
            json={"name": "secrets-demo", "url": "https://github.com/acme/x.git", "default_ref": "main"},
            headers=headers,
        )
    ).json()
    async with SessionLocal() as db:
        await db.execute(update(GitRepo).where(GitRepo.id == repo["id"]).values(url=str(origin)))
        await db.commit()

    script = (
        await client.post(
            "/api/git/scripts",
            json={
                "repo_id": repo["id"],
                "name": "show",
                "entry_path": "show.sh",
                # No virtualenv: this test is about secrets, and building
                # one would add seconds for no coverage.
                "venv_mode": "off",
            },
            headers=headers,
        )
    ).json()

    run = await client.post(f"/api/git/scripts/{script['id']}/run", json={}, headers=headers)
    assert run.status_code == 200, run.text
    status = await _await_run(run.json()["run_id"])

    backlog, _q = script_runner.subscribe(run.json()["run_id"])
    output = "\n".join(backlog)

    assert status["success"] is True, output
    # The secret was injected: the script found it rather than 'MISSING'.
    assert "secret is ***redacted***" in output, output
    # ...and the plaintext is nowhere in the log.
    assert value not in output, output
    # A secret the user does not have is simply absent, not empty-string.
    assert "other is MISSING" in output, output

    # The stored copy in the run history must be scrubbed too - it is read
    # back by the Runner history view and survives long after the stream.
    job_number = run.json()["job_number"]
    history = await client.get(f"/api/git/runs/{job_number}", headers=headers)
    assert history.status_code == 200, history.text
    assert value not in history.text

    used = await client.get("/api/git/secrets", headers=headers)
    assert used.json()[0]["last_used_at"] is not None


@requires_git
async def test_run_refuses_to_start_when_a_secret_cannot_be_decrypted(
    client: AsyncClient, admin_token: str, tmp_path: Path, monkeypatch
):
    """Running with the variable silently unset is the worse failure: the
    script would authenticate as nobody, often against production, and the
    cause would surface nowhere near the effect."""
    from sqlalchemy import update

    from app.database import SessionLocal
    from app.models.git import GitRepo, UserSecret
    from app.services import repo_runner as rr
    from app.services import script_runner

    headers = auth(admin_token)
    created = await client.post(
        "/api/git/secrets",
        json={"name": "BROKEN_SECRET", "value": "a-perfectly-fine-value"},
        headers=headers,
    )
    secret_id = created.json()["id"]

    origin = tmp_path / "broken-origin"
    _make_secret_repo(origin)
    monkeypatch.setattr(rr, "normalise_clone_url", lambda url: url)

    repo = (
        await client.post(
            "/api/git/repos",
            json={"name": "broken", "url": "https://github.com/acme/y.git", "default_ref": "main"},
            headers=headers,
        )
    ).json()

    # Simulate the real cause: THANOS_SECRET_KEY was rotated, so the
    # ciphertext no longer opens.
    async with SessionLocal() as db:
        await db.execute(update(GitRepo).where(GitRepo.id == repo["id"]).values(url=str(origin)))
        await db.execute(update(UserSecret).where(UserSecret.id == secret_id).values(encrypted_value="garbage"))
        await db.commit()

    script = (
        await client.post(
            "/api/git/scripts",
            json={
                "repo_id": repo["id"],
                "name": "show",
                "entry_path": "show.sh",
                "venv_mode": "off",
            },
            headers=headers,
        )
    ).json()

    run = await client.post(f"/api/git/scripts/{script['id']}/run", json={}, headers=headers)
    status = await _await_run(run.json()["run_id"])

    backlog, _q = script_runner.subscribe(run.json()["run_id"])
    output = "\n".join(backlog)
    assert status["success"] is False
    assert "BROKEN_SECRET" in output
    assert "re-entered" in output or "could not be decrypted" in output


async def test_an_admin_cannot_touch_another_users_secret_at_all(client: AsyncClient, admin_token: str):
    """The one place in Thanos where the admin role is not absolute.

    "Admins can manage but not read" was tried and rejected: an admin able
    to replace a value can substitute one they know and read it back out of
    the next run, so the distinction protected nothing. A secret belongs to
    the person who created it, and the API answers 404 - not 403 - so it
    does not even confirm the secret exists.
    """
    from app.database import SessionLocal
    from app.models.user import User as UserModel
    from app.services import user_secrets

    other_token = await make_user(client, admin_token, "ownerofsecret")
    value = "another-users-private-value"
    created = await client.post(
        "/api/git/secrets",
        json={"name": "THEIR_SECRET", "value": value},
        headers=auth(other_token),
    )
    secret_id = created.json()["id"]

    assert (await client.get("/api/git/secrets", headers=auth(admin_token))).json() == []
    assert (
        await client.patch(
            f"/api/git/secrets/{secret_id}",
            json={"description": "flagged for cleanup"},
            headers=auth(admin_token),
        )
    ).status_code == 404
    assert (
        await client.patch(
            f"/api/git/secrets/{secret_id}",
            json={"value": "swapped-so-i-could-read-it-back"},
            headers=auth(admin_token),
        )
    ).status_code == 404
    assert (await client.delete(f"/api/git/secrets/{secret_id}", headers=auth(admin_token))).status_code == 404

    # And the admin's own runs still receive nothing.
    async with SessionLocal() as db:
        from sqlalchemy import select as sa_select

        admin_id = (await db.execute(sa_select(UserModel.id).where(UserModel.username == "admin"))).scalar_one()
        resolved = await user_secrets.resolve_for_run(db, admin_id)
    assert "THEIR_SECRET" not in resolved.values

    # The owner is unaffected.
    assert (await client.delete(f"/api/git/secrets/{secret_id}", headers=auth(other_token))).status_code == 204


async def test_an_admin_cannot_plant_a_secret_in_a_team_they_do_not_edit(
    client: AsyncClient, admin_token: str, team_id: int
):
    """The mirror image of reading someone's secret.

    `assert_can_edit_team` treats an admin as an editor of every team,
    which is right for repos and scripts and wrong here: a value dropped
    into a team's scope is silently picked up by that team's runs under a
    name their scripts already reference. Secrets use editor membership
    only, so this is refused.
    """
    from sqlalchemy import delete

    from app.database import SessionLocal
    from app.models.team import TeamMembership
    from app.models.user import User as UserModel

    async with SessionLocal() as db:
        from sqlalchemy import select as sa_select

        admin_id = (await db.execute(sa_select(UserModel.id).where(UserModel.username == "admin"))).scalar_one()
        await db.execute(
            delete(TeamMembership).where(TeamMembership.user_id == admin_id, TeamMembership.team_id == team_id)
        )
        await db.commit()

    resp = await client.post(
        "/api/git/secrets",
        json={"name": "PLANTED", "value": "value-long-enough", "team_id": team_id},
        headers=auth(admin_token),
    )
    assert resp.status_code == 403
    assert "editor access" in resp.text
