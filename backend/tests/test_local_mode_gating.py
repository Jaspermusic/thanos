"""Feature-gating tests for local deployment mode.

Verifies that multi-user/team features are correctly refused with 404 in
local mode, while core single-user functionality (login, self password
change, personal notes, personal secrets) remains fully operational.

The mode switch works because `app.features.current_mode()` reads
`settings.mode` at call time (not import time), so monkeypatching the
setting mid-test is reliable without any module-reload gymnastics.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from app.config import settings

pytestmark = pytest.mark.asyncio

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# Teams router – Feature.teams
# ---------------------------------------------------------------------------


async def test_teams_reachable_in_server_mode(client: AsyncClient, admin_token: str):
    resp = await client.get("/api/teams", headers=_auth(admin_token))
    assert resp.status_code == 200


async def test_teams_list_404_in_local_mode(client: AsyncClient, admin_token: str, monkeypatch):
    monkeypatch.setattr(settings, "mode", "local")
    resp = await client.get("/api/teams", headers=_auth(admin_token))
    assert resp.status_code == 404


async def test_teams_create_404_in_local_mode(client: AsyncClient, admin_token: str, monkeypatch):
    monkeypatch.setattr(settings, "mode", "local")
    resp = await client.post(
        "/api/teams",
        json={"name": "Blocked Team"},
        headers=_auth(admin_token),
    )
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Audit router – Feature.audit_log
# ---------------------------------------------------------------------------


async def test_audit_reachable_in_server_mode(client: AsyncClient, admin_token: str):
    resp = await client.get("/api/audit", headers=_auth(admin_token))
    assert resp.status_code == 200


async def test_audit_404_in_local_mode(client: AsyncClient, admin_token: str, monkeypatch):
    monkeypatch.setattr(settings, "mode", "local")
    resp = await client.get("/api/audit", headers=_auth(admin_token))
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Auth – user management gated, self-service ungated
# ---------------------------------------------------------------------------


async def test_create_user_reachable_in_server_mode(client: AsyncClient, admin_token: str):
    resp = await client.post(
        "/api/auth/users",
        json={"username": "newuser", "password": "longpassword123"},
        headers=_auth(admin_token),
    )
    assert resp.status_code == 201


async def test_create_user_404_in_local_mode(client: AsyncClient, admin_token: str, monkeypatch):
    monkeypatch.setattr(settings, "mode", "local")
    resp = await client.post(
        "/api/auth/users",
        json={"username": "newuser", "password": "longpassword123"},
        headers=_auth(admin_token),
    )
    assert resp.status_code == 404


async def test_list_users_404_in_local_mode(client: AsyncClient, admin_token: str, monkeypatch):
    monkeypatch.setattr(settings, "mode", "local")
    resp = await client.get("/api/auth/users", headers=_auth(admin_token))
    assert resp.status_code == 404


async def test_update_user_404_in_local_mode(client: AsyncClient, admin_token: str, monkeypatch):
    monkeypatch.setattr(settings, "mode", "local")
    resp = await client.patch(
        "/api/auth/users/999",
        json={"username": "renamed"},
        headers=_auth(admin_token),
    )
    assert resp.status_code == 404


async def test_delete_user_404_in_local_mode(client: AsyncClient, admin_token: str, monkeypatch):
    monkeypatch.setattr(settings, "mode", "local")
    resp = await client.delete("/api/auth/users/999", headers=_auth(admin_token))
    assert resp.status_code == 404


async def test_login_works_in_local_mode(client: AsyncClient, monkeypatch):
    """The single admin must always be able to log in – this is the most
    critical test in the file."""
    monkeypatch.setattr(settings, "mode", "local")
    resp = await client.post(
        "/api/auth/login",
        data={
            "username": settings.seed_admin_username,
            "password": settings.seed_admin_password,
        },
    )
    assert resp.status_code == 200
    assert "access_token" in resp.json()


async def test_me_works_in_local_mode(client: AsyncClient, admin_token: str, monkeypatch):
    monkeypatch.setattr(settings, "mode", "local")
    resp = await client.get("/api/auth/me", headers=_auth(admin_token))
    assert resp.status_code == 200


async def test_self_password_change_works_in_local_mode(client: AsyncClient, monkeypatch):
    """Self-service password change must survive local mode – the admin
    still needs it to rotate their own credentials."""
    # Log in first (before switching mode, but the token stays valid).
    login_resp = await client.post(
        "/api/auth/login",
        data={
            "username": settings.seed_admin_username,
            "password": settings.seed_admin_password,
        },
    )
    assert login_resp.status_code == 200
    token = login_resp.json()["access_token"]

    monkeypatch.setattr(settings, "mode", "local")
    resp = await client.patch(
        "/api/auth/me/password",
        json={
            "current_password": settings.seed_admin_password,
            "new_password": "a-brand-new-password-42",
        },
        headers=_auth(token),
    )
    assert resp.status_code == 200
    assert "access_token" in resp.json()


# ---------------------------------------------------------------------------
# Notes – personal notes work, team sharing refused
# ---------------------------------------------------------------------------


async def test_personal_note_works_in_local_mode(client: AsyncClient, admin_token: str, monkeypatch):
    """Personal notes are core local functionality."""
    monkeypatch.setattr(settings, "mode", "local")
    headers = _auth(admin_token)

    create = await client.post(
        "/api/notes",
        json={"title": "Local Note", "content": "works offline", "tags": "local"},
        headers=headers,
    )
    assert create.status_code == 201, create.text
    note_id = create.json()["id"]

    get = await client.get(f"/api/notes/{note_id}", headers=headers)
    assert get.status_code == 200
    assert get.json()["title"] == "Local Note"

    listed = await client.get("/api/notes", headers=headers)
    assert listed.status_code == 200
    assert any(n["id"] == note_id for n in listed.json())


async def test_team_sharing_note_404_in_local_mode(client: AsyncClient, admin_token: str, team_id: int, monkeypatch):
    """Attempting to share a note with a team must fail in local mode."""
    monkeypatch.setattr(settings, "mode", "local")
    resp = await client.post(
        "/api/notes",
        json={"title": "Shared Note", "content": "nope", "tags": "", "team_id": team_id},
        headers=_auth(admin_token),
    )
    assert resp.status_code == 404


async def test_team_sharing_note_works_in_server_mode(client: AsyncClient, admin_token: str, team_id: int):
    """Baseline: sharing a note with a team works in server mode."""
    resp = await client.post(
        "/api/notes",
        json={"title": "Team Note", "content": "shared", "tags": "", "team_id": team_id},
        headers=_auth(admin_token),
    )
    assert resp.status_code == 201


# ---------------------------------------------------------------------------
# Git secrets – personal secrets work, team sharing refused
# ---------------------------------------------------------------------------


async def test_personal_secret_works_in_local_mode(client: AsyncClient, admin_token: str, monkeypatch):
    """Personal runner secrets are core local functionality."""
    monkeypatch.setattr(settings, "mode", "local")
    headers = _auth(admin_token)

    create = await client.post(
        "/api/git/secrets",
        json={"name": "MY_TOKEN", "value": "supersecret123", "description": "a test secret"},
        headers=headers,
    )
    assert create.status_code == 201, create.text

    listed = await client.get("/api/git/secrets", headers=headers)
    assert listed.status_code == 200
    assert any(s["name"] == "MY_TOKEN" for s in listed.json())


async def test_team_sharing_secret_404_in_local_mode(client: AsyncClient, admin_token: str, team_id: int, monkeypatch):
    monkeypatch.setattr(settings, "mode", "local")
    resp = await client.post(
        "/api/git/secrets",
        json={
            "name": "TEAM_TOKEN",
            "value": "supersecret123",
            "description": "shared secret",
            "team_id": team_id,
        },
        headers=_auth(admin_token),
    )
    assert resp.status_code == 404
