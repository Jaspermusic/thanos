"""Shared pytest fixtures: an isolated test database + an httpx AsyncClient
wired directly to the FastAPI ASGI app (no real network socket needed).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import database as db_module
from app.config import settings


@pytest.fixture(autouse=True)
def _reset_login_lockout_state():
    """The login brute-force throttle (security.py) is deliberately a
    process-global in-memory dict, not per-test-DB state - so without this,
    a test that intentionally fails login a few times (or just runs after
    one that did) could spuriously lock out `admin` for every later test in
    the same pytest session."""
    from app import security

    security._login_failures.clear()
    yield
    security._login_failures.clear()


@pytest_asyncio.fixture
async def client(tmp_path: Path):
    # Point the app at an isolated on-disk sqlite file per test, so tests
    # never depend on - or pollute - the real runtime data directory.
    test_db_path = tmp_path / "test.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{test_db_path}", future=True)
    test_session_local = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    db_module.engine = test_engine
    db_module.SessionLocal = test_session_local
    # Never let tests hit the real ServiceNow API - freeze sync behavior is
    # covered by dedicated unit tests with mocked httpx calls instead.
    settings.snow_sync_enabled = False

    # Import app.main AFTER patching database so its module-level references
    # (used inside routers via `from app.database import get_db`) resolve
    # through the same db_module whose engine/SessionLocal we just swapped.
    from app.main import app

    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac

    await test_engine.dispose()


@pytest_asyncio.fixture
async def admin_token(client: AsyncClient) -> str:
    resp = await client.post(
        "/api/auth/login",
        data={"username": settings.seed_admin_username, "password": settings.seed_admin_password},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


@pytest_asyncio.fixture
async def team_id(client: AsyncClient, admin_token: str) -> int:
    """A default team for tests that just need *some* team to attach tasks/
    release trains to - a site admin can edit any team regardless of
    membership rows (see `security.can_edit_team`), so this is always
    immediately usable without extra membership setup."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.post("/api/teams", json={"key": "test-team", "name": "Test Team"}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


@pytest.fixture
def runtime_settings(monkeypatch):
    """Override DB-backed runtime settings for the duration of one test.

    Retention windows, SNOW tuning and the like used to be read straight
    off `app.config.settings`, so tests patched that object. They now come
    from the runtime settings cache (env vars only seed its defaults), so
    patching the env object no longer has any effect on a running app.
    This fixture patches the cache instead, which is what the code reads.

    Usage:  runtime_settings(audit_retention_days=30)
    """
    from app.services import app_settings as app_settings_service

    def _apply(**values):
        patched = app_settings_service.current().model_copy(update=values)
        monkeypatch.setattr(app_settings_service, "_cache", patched)
        return patched

    return _apply
