"""Railguards that keep a personal (local-mode) copy of Thanos from
trampling a shared bucket.

The scenarios here are the ones that lose other people's data quietly:

  * a laptop copy started from a checkout that carries the server's .env,
    booting with the shared bucket already configured *and enabled*;
  * two people pasting the same runbook bucket URI into their own copies,
    so the second one's first push lands on top of the first one's archives
    and pruning eats them;
  * pulling the team's server archive "just to look at it", which restores
    the source deployment's settings row - shared bucket, enabled - and
    turns a laptop into an unscheduled writer to the team's folder.

All three are silent until someone needs a restore, which is the worst
possible moment to discover them.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from app.config import settings
from app.services import cloud_backup
from app.services import db_backup as db_backup_module
from app.services.cloud_backup import CloudBackupError

from .test_cloud_backup import BUCKET_URI, FakeBucket


@pytest.fixture
def fake_bucket(tmp_path, monkeypatch) -> FakeBucket:
    """A local re-declaration of the gcloud emulator rather than an import of
    the one in test_cloud_backup: importing a fixture makes every test that
    names it as a parameter look like a redefinition, and the shadowing is
    the kind of thing that quietly stops working after a refactor."""
    bucket = FakeBucket(tmp_path / "bucket")
    monkeypatch.setattr(cloud_backup, "run_gcloud", bucket.run)
    monkeypatch.setattr(cloud_backup, "_gcloud_binary", lambda: "/usr/bin/gcloud")
    # Keep every file these tests write inside tmp_path - never the real
    # thanos_data/ directories.
    monkeypatch.setattr(db_backup_module, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(settings, "quarantine_dir", tmp_path / "quarantine")
    return bucket


async def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def local_mode(monkeypatch):
    """Run the app in local mode. `features.current_mode()` reads
    `settings.mode` at call time, so patching the settings object is enough
    and needs no re-import.

    NOTE ON FIXTURE ORDER: this must be requested BEFORE `client` in a test's
    signature. Pytest instantiates fixtures in parameter order, and `client`
    runs the app's lifespan, which starts the scheduler, which calls
    `get_state()` - creating the settings row from whatever `settings` held
    at that moment. Patch afterwards and the row has already been seeded.
    """
    monkeypatch.setattr(settings, "mode", "local")
    return True


@pytest.fixture
def env_bucket(monkeypatch):
    """Simulate a .env that configures and enables the shared bucket, as a
    server deployment's would. Same ordering rule as `local_mode`."""
    monkeypatch.setattr(settings, "cloud_backup_enabled", True)
    monkeypatch.setattr(settings, "cloud_backup_uri", BUCKET_URI)
    return BUCKET_URI


# --------------------------------------------------------------------------
# Defaults must not be inherited from a server .env
# --------------------------------------------------------------------------


async def test_local_mode_ignores_the_environment_bucket_defaults(
    local_mode, env_bucket, client: AsyncClient, admin_token: str, fake_bucket: FakeBucket
):
    """A checkout carrying the server's .env must not hand a personal copy a
    pre-configured, pre-enabled destination."""
    resp = await client.get("/api/admin/cloud/status", headers=await _headers(admin_token))
    assert resp.status_code == 200, resp.text
    state = resp.json()

    assert state["enabled"] is False
    assert state["bucket_uri"] == ""
    assert state["configured"] is False


async def test_server_mode_still_seeds_from_the_environment(
    env_bucket, client: AsyncClient, admin_token: str, fake_bucket: FakeBucket
):
    """The counterpart: on a server, seeding from .env is what makes
    "clone the repo onto a new box and pull the data back" work, so local
    mode's opt-out must not have leaked into the default path."""
    resp = await client.get("/api/admin/cloud/status", headers=await _headers(admin_token))
    assert resp.status_code == 200, resp.text
    state = resp.json()

    assert state["enabled"] is True
    assert state["bucket_uri"] == BUCKET_URI


# --------------------------------------------------------------------------
# First push into a non-empty folder
# --------------------------------------------------------------------------


async def test_first_push_into_a_non_empty_folder_is_refused_in_local_mode(
    local_mode, client: AsyncClient, admin_token: str, fake_bucket: FakeBucket
):
    # Someone else's archive is already sitting in the shared folder.
    fake_bucket.root.mkdir(parents=True, exist_ok=True)
    (fake_bucket.root / "thanos-data-20260101-000000-aaaa.tar.gz").write_bytes(b"someone else's data")

    resp = await client.put(
        "/api/admin/cloud/settings",
        json={"bucket_uri": BUCKET_URI, "enabled": True},
        headers=await _headers(admin_token),
    )
    assert resp.status_code == 200, resp.text

    resp = await client.post("/api/admin/cloud/push", headers=await _headers(admin_token))
    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert "already contains" in detail
    # The message has to tell them what to do, not just say no.
    assert "a folder of your own" in detail

    # Nothing of ours was written.
    assert sorted(p.name for p in fake_bucket.root.glob("*.tar.gz")) == ["thanos-data-20260101-000000-aaaa.tar.gz"]


async def test_first_push_into_an_empty_folder_succeeds_and_claims_it(
    local_mode, client: AsyncClient, admin_token: str, fake_bucket: FakeBucket
):
    resp = await client.put(
        "/api/admin/cloud/settings",
        json={"bucket_uri": BUCKET_URI, "enabled": True},
        headers=await _headers(admin_token),
    )
    assert resp.status_code == 200, resp.text

    first = await client.post("/api/admin/cloud/push", headers=await _headers(admin_token))
    assert first.status_code == 201, first.text

    # The second push must NOT trip over the archive the first one left -
    # the guard is "is this folder someone else's", not "is it empty".
    second = await client.post("/api/admin/cloud/push", headers=await _headers(admin_token))
    assert second.status_code == 201, second.text


async def test_repointing_the_bucket_re_arms_the_guard(
    local_mode, client: AsyncClient, admin_token: str, fake_bucket: FakeBucket
):
    """Ownership is per-destination. Without clearing the claim on edit, the
    check could be side-stepped by pushing to an empty folder once and then
    repointing at the shared one."""
    await client.put(
        "/api/admin/cloud/settings",
        json={"bucket_uri": BUCKET_URI, "enabled": True},
        headers=await _headers(admin_token),
    )
    assert (await client.post("/api/admin/cloud/push", headers=await _headers(admin_token))).status_code == 201

    # Repoint. FakeBucket maps every gs:// URI onto the same directory, so
    # the "new" destination still lists the archive we just pushed - which
    # is exactly the situation the guard exists for.
    other = "gs://test-bucket/atsev2/someone-elses-folder"
    resp = await client.put(
        "/api/admin/cloud/settings",
        json={"bucket_uri": other},
        headers=await _headers(admin_token),
    )
    assert resp.status_code == 200, resp.text

    blocked = await client.post("/api/admin/cloud/push", headers=await _headers(admin_token))
    assert blocked.status_code == 400, blocked.text
    assert "already contains" in blocked.json()["detail"]


async def test_server_mode_pushes_into_a_non_empty_folder_without_complaint(
    client: AsyncClient, admin_token: str, fake_bucket: FakeBucket
):
    """A shared server is a single instance by definition. Applying the
    emptiness check there would mean every existing deployment's scheduled
    backup starts failing on upgrade - a regression, not a safeguard."""
    fake_bucket.root.mkdir(parents=True, exist_ok=True)
    (fake_bucket.root / "thanos-data-20260101-000000-aaaa.tar.gz").write_bytes(b"an earlier archive")

    await client.put(
        "/api/admin/cloud/settings",
        json={"bucket_uri": BUCKET_URI, "enabled": True},
        headers=await _headers(admin_token),
    )
    resp = await client.post("/api/admin/cloud/push", headers=await _headers(admin_token))
    assert resp.status_code == 201, resp.text


# --------------------------------------------------------------------------
# The guard's own unit-level behaviour
# --------------------------------------------------------------------------


async def test_guard_is_a_no_op_once_the_uri_is_claimed(fake_bucket: FakeBucket, local_mode):
    """Claim matching is done on the normalized URI, so a trailing slash in
    the stored value must not re-arm the guard."""

    class _State:
        claimed_uri = BUCKET_URI + "/"

    fake_bucket.root.mkdir(parents=True, exist_ok=True)
    (fake_bucket.root / "thanos-data-20260101-000000-aaaa.tar.gz").write_bytes(b"ours")

    # Must not raise.
    await cloud_backup._guard_first_push(_State(), BUCKET_URI)


async def test_guard_reports_the_object_count_it_found(fake_bucket: FakeBucket, local_mode):
    class _State:
        claimed_uri = ""

    fake_bucket.root.mkdir(parents=True, exist_ok=True)
    for i in range(3):
        (fake_bucket.root / f"thanos-data-2026010{i}-000000-aaaa.tar.gz").write_bytes(b"x")

    with pytest.raises(CloudBackupError) as exc:
        await cloud_backup._guard_first_push(_State(), BUCKET_URI)
    assert "3 Thanos backup object(s)" in str(exc.value)


# --------------------------------------------------------------------------
# The one-time migration backfill
# --------------------------------------------------------------------------


async def test_claimed_uri_backfill_protects_existing_deployments(tmp_path):
    """An install that has been happily pushing for months must not have its
    scheduled backup start failing the moment it picks up this release.

    The backfill runs exactly once, inside the ALTER TABLE that adds the
    column - not lazily on read. Doing it on read cannot distinguish "this
    row predates the column" from "the admin just repointed the bucket, so
    the claim was deliberately cleared", and would silently resurrect the
    claim and disarm the guard.
    """
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.database import _backfill_new_column

    db_path = tmp_path / "legacy.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", future=True)
    try:
        async with engine.begin() as conn:
            # Pre-migration shape: no claimed_uri column at all.
            await conn.execute(
                text(
                    """
                    CREATE TABLE cloud_backup_state (
                        id INTEGER NOT NULL PRIMARY KEY,
                        bucket_uri VARCHAR(500) NOT NULL DEFAULT '',
                        last_success_at DATETIME
                    )
                    """
                )
            )
            # 1: an established deployment. 2: configured but never succeeded.
            # 3: never configured at all.
            await conn.execute(
                text(
                    "INSERT INTO cloud_backup_state (id, bucket_uri, last_success_at) VALUES "
                    "(1, 'gs://b/established', '2026-01-01 00:00:00'), "
                    "(2, 'gs://b/never-ran', NULL), "
                    "(3, '', '2026-01-01 00:00:00')"
                )
            )
            await conn.execute(text("ALTER TABLE cloud_backup_state ADD COLUMN claimed_uri VARCHAR(500) DEFAULT ''"))
            await _backfill_new_column(conn, "cloud_backup_state", "claimed_uri")

        async with engine.connect() as conn:
            rows = (await conn.execute(text("SELECT id, claimed_uri FROM cloud_backup_state ORDER BY id"))).fetchall()

        claims = {row[0]: row[1] for row in rows}
        # Proven ownership: keeps working without the admin doing anything.
        assert claims[1] == "gs://b/established"
        # No successful push means no established ownership - the guard
        # should still run the first time it tries.
        assert claims[2] == ""
        # Nothing configured, nothing to claim.
        assert claims[3] == ""
    finally:
        await engine.dispose()


async def test_backfill_ignores_unrelated_columns(tmp_path):
    """The helper is dispatched by (table, column); anything else must be a
    no-op rather than, say, raising on a table that has no such column."""
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.database import _backfill_new_column

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'x.db'}", future=True)
    try:
        async with engine.begin() as conn:
            await _backfill_new_column(conn, "tasks", "title")
            await _backfill_new_column(conn, "cloud_backup_state", "keep")
    finally:
        await engine.dispose()
