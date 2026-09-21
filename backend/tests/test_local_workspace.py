"""Tests for local-mode workspace provisioning and task defaults.

Covers:
- ``ensure_local_workspace`` idempotency (3 calls → 1 team/app/release)
- no-op in server mode
- task creation without app/release in local mode
- task appears on calendar
- server mode still requires team_id
- local admin can edit and delete tasks
- local admin password sync from .env
- recurring task creation without team_id in local mode
"""

from __future__ import annotations

from datetime import date
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import database as db_module
from app.config import settings
from app.models.task import AppEntity, Release
from app.models.team import Team
from app.seed import (
    LOCAL_APP_NAME,
    LOCAL_RELEASE_NAME,
    LOCAL_TEAM_KEY,
    LOCAL_TEAM_NAME,
    ensure_local_workspace,
    sync_local_admin_password,
)

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def local_client(tmp_path):
    """An httpx AsyncClient wired to a Thanos instance running in local mode."""
    test_db_path = tmp_path / "test_local.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{test_db_path}", future=True)
    test_session_local = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    db_module.engine = test_engine
    db_module.SessionLocal = test_session_local
    settings.snow_sync_enabled = False

    from app.main import app

    with patch("app.features.is_local", return_value=True):
        async with app.router.lifespan_context(app):
            # The lifespan doesn't call ensure_local_workspace or
            # sync_local_admin_password yet (that's for the parent to wire
            # into main.py). Call them here so the test workspace exists.
            async with test_session_local() as db:
                await ensure_local_workspace(db)
                await sync_local_admin_password(db)
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as ac:
                yield ac

    await test_engine.dispose()


@pytest_asyncio.fixture
async def local_admin_token(local_client: AsyncClient) -> str:
    resp = await local_client.post(
        "/api/auth/login",
        data={"username": settings.seed_admin_username, "password": settings.seed_admin_password},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


@pytest_asyncio.fixture
async def local_db(tmp_path):
    """A raw async DB session in local mode for unit-testing seed functions."""
    test_db_path = tmp_path / "test_seed.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{test_db_path}", future=True)
    test_session_local = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    db_module.engine = test_engine
    db_module.SessionLocal = test_session_local

    from app.database import Base

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with test_session_local() as session:
        yield session

    await test_engine.dispose()


# ---------------------------------------------------------------------------
# ensure_local_workspace: idempotency
# ---------------------------------------------------------------------------


async def test_ensure_local_workspace_idempotent(local_db: AsyncSession):
    """Calling ensure_local_workspace 3 times must produce exactly one
    team, one app, and one release — never duplicates."""
    with patch("app.features.is_local", return_value=True):
        await ensure_local_workspace(local_db)
        await ensure_local_workspace(local_db)
        await ensure_local_workspace(local_db)

    teams = (await local_db.execute(select(Team).where(Team.key == LOCAL_TEAM_KEY))).scalars().all()
    assert len(teams) == 1
    assert teams[0].name == LOCAL_TEAM_NAME

    apps = (
        (
            await local_db.execute(
                select(AppEntity).where(AppEntity.name == LOCAL_APP_NAME, AppEntity.team_id == teams[0].id)
            )
        )
        .scalars()
        .all()
    )
    assert len(apps) == 1

    releases = (
        (
            await local_db.execute(
                select(Release).where(Release.app_id == apps[0].id, Release.name == LOCAL_RELEASE_NAME)
            )
        )
        .scalars()
        .all()
    )
    assert len(releases) == 1


async def test_ensure_local_workspace_noop_in_server_mode(local_db: AsyncSession):
    """In server mode, ensure_local_workspace must do absolutely nothing."""
    with patch("app.features.is_local", return_value=False):
        await ensure_local_workspace(local_db)

    teams = (await local_db.execute(select(Team).where(Team.key == LOCAL_TEAM_KEY))).scalars().all()
    assert len(teams) == 0


# ---------------------------------------------------------------------------
# Task creation in local mode
# ---------------------------------------------------------------------------


async def test_create_task_no_app_in_local_mode(local_client: AsyncClient, local_admin_token: str):
    """In local mode, creating a task without team/app/release succeeds and
    lands in the default workspace."""
    headers = {"Authorization": f"Bearer {local_admin_token}"}
    resp = await local_client.post(
        "/api/tasks",
        json={"title": "Deploy hotfix"},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["title"] == "Deploy hotfix"
    assert body["app_name"] == "General"
    assert body["release_name"] == "Default"
    assert body["team_id"] is not None


async def test_task_appears_on_calendar(local_client: AsyncClient, local_admin_token: str):
    """A task created with a due_date in local mode shows up on the
    calendar endpoint."""
    headers = {"Authorization": f"Bearer {local_admin_token}"}
    today = date.today().isoformat()
    resp = await local_client.post(
        "/api/tasks",
        json={"title": "Calendar task", "due_date": today},
        headers=headers,
    )
    assert resp.status_code == 201

    resp = await local_client.get(
        f"/api/calendar?start={today}&end={today}",
        headers=headers,
    )
    assert resp.status_code == 200
    entries = resp.json()
    titles = [e["title"] for e in entries]
    assert "Calendar task" in titles


async def test_task_appears_in_day_listing(local_client: AsyncClient, local_admin_token: str):
    """A task created in local mode appears when listing tasks."""
    headers = {"Authorization": f"Bearer {local_admin_token}"}
    resp = await local_client.post(
        "/api/tasks",
        json={"title": "Listed task"},
        headers=headers,
    )
    assert resp.status_code == 201

    resp = await local_client.get("/api/tasks", headers=headers)
    assert resp.status_code == 200
    titles = [t["title"] for t in resp.json()]
    assert "Listed task" in titles


# ---------------------------------------------------------------------------
# Server mode: team_id still required
# ---------------------------------------------------------------------------


async def test_server_mode_requires_team_id(client: AsyncClient, admin_token: str):
    """In server mode, omitting team_id from task creation must fail."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.post(
        "/api/tasks",
        json={"title": "No team", "app_name": "X", "release_name": "Y"},
        headers=headers,
    )
    assert resp.status_code == 422


async def test_server_mode_task_creation_unchanged(client: AsyncClient, admin_token: str, team_id: int):
    """Server mode task creation with explicit team/app/release works
    exactly as before."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.post(
        "/api/tasks",
        json={
            "team_id": team_id,
            "app_name": "payments",
            "release_name": "R1",
            "title": "Server task",
        },
        headers=headers,
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["app_name"] == "payments"
    assert body["release_name"] == "R1"
    assert body["team_id"] == team_id


# ---------------------------------------------------------------------------
# Local admin can edit and delete
# ---------------------------------------------------------------------------


async def test_local_admin_can_edit_task(local_client: AsyncClient, local_admin_token: str):
    headers = {"Authorization": f"Bearer {local_admin_token}"}
    resp = await local_client.post(
        "/api/tasks",
        json={"title": "Edit me"},
        headers=headers,
    )
    assert resp.status_code == 201
    task_id = resp.json()["id"]

    resp = await local_client.patch(
        f"/api/tasks/{task_id}",
        json={"title": "Edited"},
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["title"] == "Edited"


async def test_local_admin_can_delete_task(local_client: AsyncClient, local_admin_token: str):
    headers = {"Authorization": f"Bearer {local_admin_token}"}
    resp = await local_client.post(
        "/api/tasks",
        json={"title": "Delete me"},
        headers=headers,
    )
    assert resp.status_code == 201
    task_id = resp.json()["id"]

    resp = await local_client.delete(f"/api/tasks/{task_id}", headers=headers)
    assert resp.status_code == 204


# ---------------------------------------------------------------------------
# Password sync
# ---------------------------------------------------------------------------


async def test_sync_local_admin_password(local_db: AsyncSession):
    """When the .env password changes, sync_local_admin_password updates
    the stored hash in local mode."""
    from app.models.user import User
    from app.security import hash_password, verify_password

    admin = User(
        username=settings.seed_admin_username,
        hashed_password=hash_password("old_password"),
        role="admin",
    )
    local_db.add(admin)
    await local_db.commit()

    with patch("app.features.is_local", return_value=True):
        await sync_local_admin_password(local_db)

    await local_db.refresh(admin)
    assert verify_password(settings.seed_admin_password, admin.hashed_password)
    # A forced reset must also retire tokens minted against the old password.
    # Someone who edits .env because they think the old one leaked would
    # reasonably expect open sessions to stop working; a "reset" that leaves
    # them valid is not a reset at all.
    assert admin.sessions_valid_from is not None


async def test_sync_local_admin_password_noop_when_matching(local_db: AsyncSession):
    """If the stored password already matches .env, no update occurs."""
    from app.models.user import User
    from app.security import hash_password

    admin = User(
        username=settings.seed_admin_username,
        hashed_password=hash_password(settings.seed_admin_password),
        role="admin",
    )
    local_db.add(admin)
    await local_db.commit()
    original_hash = admin.hashed_password

    with patch("app.features.is_local", return_value=True):
        await sync_local_admin_password(local_db)

    await local_db.refresh(admin)
    # Hash unchanged (no unnecessary re-hash)
    assert admin.hashed_password == original_hash


async def test_sync_local_admin_password_noop_in_server_mode(local_db: AsyncSession):
    """In server mode, sync_local_admin_password does nothing even if
    passwords differ."""
    from app.models.user import User
    from app.security import hash_password, verify_password

    old_hash = hash_password("different_password")
    admin = User(
        username=settings.seed_admin_username,
        hashed_password=old_hash,
        role="admin",
    )
    local_db.add(admin)
    await local_db.commit()

    with patch("app.features.is_local", return_value=False):
        await sync_local_admin_password(local_db)

    await local_db.refresh(admin)
    assert admin.hashed_password == old_hash
    assert not verify_password(settings.seed_admin_password, admin.hashed_password)


# ---------------------------------------------------------------------------
# Recurring task creation in local mode
# ---------------------------------------------------------------------------


async def test_recurring_task_no_team_in_local_mode(local_client: AsyncClient, local_admin_token: str):
    """In local mode, creating a recurring task without team_id succeeds."""
    headers = {"Authorization": f"Bearer {local_admin_token}"}
    today = date.today().isoformat()
    resp = await local_client.post(
        "/api/recurring",
        json={
            "title_template": "Release R{n}",
            "first_rule": {"effective_from": today, "interval_weeks": 2},
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["team_id"] is not None


async def test_server_mode_recurring_requires_team_id(client: AsyncClient, admin_token: str):
    """In server mode, omitting team_id from recurring task creation fails."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    today = date.today().isoformat()
    resp = await client.post(
        "/api/recurring",
        json={
            "title_template": "Release R{n}",
            "first_rule": {"effective_from": today, "interval_weeks": 2},
        },
        headers=headers,
    )
    assert resp.status_code == 422
