"""Coverage for the account-level settings store, session revocation and
the authenticated log-stream WebSocket - the three pieces of this release
that change what a *returning* user experiences, and so the three most
important not to regress silently.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.asyncio


async def _login(client: AsyncClient, username: str, password: str) -> str:
    resp = await client.post("/api/auth/login", data={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


async def test_preferences_round_trip_and_partial_updates(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}

    empty = await client.get("/api/auth/me/preferences", headers=headers)
    assert empty.status_code == 200
    # A brand-new account has every setting unset; the client falls back to
    # its own defaults rather than the server inventing them.
    assert all(value is None for value in empty.json().values())

    saved = await client.patch(
        "/api/auth/me/preferences",
        json={"theme_id": "jetbrains-dark", "timezone": "IST", "landing_page": "/calendar"},
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["theme_id"] == "jetbrains-dark"

    # A partial update must leave untouched keys alone - the UI PATCHes a
    # single setting at a time as the user flips switches.
    patched = await client.patch("/api/auth/me/preferences", json={"timezone": "UTC"}, headers=headers)
    assert patched.status_code == 200
    body = patched.json()
    assert body["timezone"] == "UTC"
    assert body["theme_id"] == "jetbrains-dark"
    assert body["landing_page"] == "/calendar"


async def test_preferences_reject_unknown_keys_and_offsite_routes(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}

    unknown = await client.patch("/api/auth/me/preferences", json={"totally_made_up": 1}, headers=headers)
    assert unknown.status_code == 422

    # landing_page is later handed to the router - an absolute URL here
    # would turn a saved preference into an open redirect.
    offsite = await client.patch(
        "/api/auth/me/preferences", json={"landing_page": "https://evil.example/x"}, headers=headers
    )
    assert offsite.status_code == 422


async def test_preferences_are_per_account(client: AsyncClient, admin_token: str):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    created = await client.post(
        "/api/auth/users", json={"username": "prefuser", "password": "pass12345"}, headers=admin_headers
    )
    assert created.status_code == 201, created.text

    await client.patch("/api/auth/me/preferences", json={"theme_id": "thanos"}, headers=admin_headers)

    other_headers = {"Authorization": f"Bearer {await _login(client, 'prefuser', 'pass12345')}"}
    other_prefs = (await client.get("/api/auth/me/preferences", headers=other_headers)).json()
    assert other_prefs["theme_id"] is None


async def test_self_password_change_returns_working_token_and_rejects_reuse(client: AsyncClient, admin_token: str):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    await client.post("/api/auth/users", json={"username": "rotator", "password": "oldpass123"}, headers=admin_headers)
    headers = {"Authorization": f"Bearer {await _login(client, 'rotator', 'oldpass123')}"}

    same = await client.patch(
        "/api/auth/me/password",
        json={"current_password": "oldpass123", "new_password": "oldpass123"},
        headers=headers,
    )
    assert same.status_code == 400

    changed = await client.patch(
        "/api/auth/me/password",
        json={"current_password": "oldpass123", "new_password": "newpass456"},
        headers=headers,
    )
    assert changed.status_code == 200, changed.text
    fresh = changed.json()["access_token"]

    # The token handed back must work immediately: the whole point is that
    # the user who just changed their password is not signed out.
    assert (await client.get("/api/auth/me", headers={"Authorization": f"Bearer {fresh}"})).status_code == 200
    assert (await _login(client, "rotator", "newpass456")) is not None


async def test_deactivating_a_user_kills_their_existing_token(client: AsyncClient, admin_token: str):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    created = await client.post(
        "/api/auth/users", json={"username": "goner", "password": "pass12345"}, headers=admin_headers
    )
    user_id = created.json()["id"]
    headers = {"Authorization": f"Bearer {await _login(client, 'goner', 'pass12345')}"}
    assert (await client.get("/api/auth/me", headers=headers)).status_code == 200

    assert (
        await client.patch(f"/api/auth/users/{user_id}", json={"is_active": False}, headers=admin_headers)
    ).status_code == 200

    assert (await client.get("/api/auth/me", headers=headers)).status_code == 401


async def test_duplicate_usernames_are_rejected_case_insensitively(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    first = await client.post("/api/auth/users", json={"username": "Dupe", "password": "pass12345"}, headers=headers)
    assert first.status_code == 201, first.text

    again = await client.post("/api/auth/users", json={"username": "dupe", "password": "pass12345"}, headers=headers)
    assert again.status_code == 409
    assert "exist" in again.json()["detail"].lower()


async def test_run_log_websocket_requires_a_valid_token(client: AsyncClient, admin_token: str):
    """The log stream replays script output, which routinely contains host
    names, resource ids and error detail - it must not be readable without
    authenticating, and an operator role is required just like running a
    script is."""
    from starlette.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from app.main import app

    with TestClient(app) as sync_client:
        with pytest.raises(WebSocketDisconnect):
            with sync_client.websocket_connect("/api/scripts/runs/does-not-matter/stream") as ws:
                ws.receive_text()

        with pytest.raises(WebSocketDisconnect):
            with sync_client.websocket_connect("/api/scripts/runs/does-not-matter/stream?token=nonsense") as ws:
                ws.receive_text()
