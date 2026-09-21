"""Coverage for the admin data-management endpoints (routers/admin.py's
`/api/admin/data/*` routes) and the underlying services/data_partition.py:
per-team/per-user overview, JSON export, and quarantine (export-then-wipe).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import AsyncClient

from app.config import settings

pytestmark = pytest.mark.asyncio


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _create_task(client: AsyncClient, headers: dict, team_id: int, title: str = "Smoke task") -> int:
    resp = await client.post(
        "/api/tasks",
        json={
            "team_id": team_id,
            "app_name": "General",
            "release_name": "Adhoc",
            "title": title,
            "due_date": "2026-08-01",
            "environment": "dev",
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def test_non_admin_cannot_reach_data_endpoints(client: AsyncClient, admin_token: str, team_id: int):
    admin_headers = _auth(admin_token)
    resp = await client.post(
        "/api/auth/users",
        json={"username": "vieweronly2", "password": "password123", "role": "viewer"},
        headers=admin_headers,
    )
    assert resp.status_code == 201, resp.text
    login = await client.post("/api/auth/login", data={"username": "vieweronly2", "password": "password123"})
    viewer_headers = _auth(login.json()["access_token"])

    for method, path, body in [
        ("GET", "/api/admin/data/overview", None),
        ("GET", f"/api/admin/data/teams/{team_id}/export", None),
        ("POST", f"/api/admin/data/teams/{team_id}/quarantine", {"confirm_name": "x"}),
    ]:
        resp = await client.request(method, path, json=body, headers=viewer_headers)
        assert resp.status_code == 403, f"{method} {path}: {resp.text}"


async def test_overview_reports_team_and_user_counts(client: AsyncClient, admin_token: str, team_id: int):
    headers = _auth(admin_token)
    await _create_task(client, headers, team_id)
    await client.post("/api/notes", json={"title": "n1", "content": "hi"}, headers=headers)

    resp = await client.get("/api/admin/data/overview", headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    team_row = next(t for t in body["teams"] if t["team_id"] == team_id)
    assert team_row["tasks"] >= 1
    assert team_row["apps"] >= 1
    assert team_row["last_activity"] is not None

    admin_user_row = next(u for u in body["users"] if u["username"] == settings.seed_admin_username)
    assert admin_user_row["notes"] >= 1


async def test_export_team_data_returns_full_json_snapshot(client: AsyncClient, admin_token: str, team_id: int):
    headers = _auth(admin_token)
    task_id = await _create_task(client, headers, team_id, title="Export me")

    resp = await client.get(f"/api/admin/data/teams/{team_id}/export", headers=headers)
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["export_kind"] == "team"
    assert payload["team"]["id"] == team_id
    assert any(t["id"] == task_id and t["title"] == "Export me" for t in payload["tasks"])
    assert "attachment" in resp.headers["content-disposition"]


async def test_export_user_data_returns_notes_and_todos(client: AsyncClient, admin_token: str):
    headers = _auth(admin_token)
    await client.post("/api/notes", json={"title": "personal", "content": "secret"}, headers=headers)

    me = await client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    user_id = me.json()["id"]

    resp = await client.get(f"/api/admin/data/users/{user_id}/export", headers=headers)
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["export_kind"] == "user"
    assert any(n["title"] == "personal" for n in payload["notes"])


async def test_quarantine_team_requires_exact_name_confirmation(
    client: AsyncClient, admin_token: str, team_id: int, tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(settings, "quarantine_dir", tmp_path / "quarantine")
    headers = _auth(admin_token)
    await _create_task(client, headers, team_id)

    wrong = await client.post(
        f"/api/admin/data/teams/{team_id}/quarantine", json={"confirm_name": "not-the-name"}, headers=headers
    )
    assert wrong.status_code == 400, wrong.text

    team = await client.get("/api/teams", headers=headers)
    team_name = next(t["name"] for t in team.json() if t["id"] == team_id)

    ok = await client.post(
        f"/api/admin/data/teams/{team_id}/quarantine", json={"confirm_name": team_name}, headers=headers
    )
    assert ok.status_code == 200, ok.text
    export_path = Path(ok.json()["export_path"])
    assert export_path.is_file()

    overview = await client.get("/api/admin/data/overview", headers=headers)
    team_row = next(t for t in overview.json()["teams"] if t["team_id"] == team_id)
    assert team_row["tasks"] == 0
    assert team_row["apps"] == 0

    # The team itself (and its membership roster) must survive - only its
    # calendar content was wiped.
    still_there = await client.get("/api/teams", headers=headers)
    assert any(t["id"] == team_id for t in still_there.json())


async def test_quarantine_user_wipes_notes_but_keeps_account(
    client: AsyncClient, admin_token: str, tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(settings, "quarantine_dir", tmp_path / "quarantine")
    headers = _auth(admin_token)
    resp = await client.post(
        "/api/auth/users",
        json={"username": "quarantineme", "password": "password123", "role": "viewer"},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    login = await client.post("/api/auth/login", data={"username": "quarantineme", "password": "password123"})
    target_headers = _auth(login.json()["access_token"])
    await client.post("/api/notes", json={"title": "throwaway", "content": "x"}, headers=target_headers)
    me = await client.get("/api/auth/me", headers=target_headers)
    user_id = me.json()["id"]

    wrong = await client.post(
        f"/api/admin/data/users/{user_id}/quarantine", json={"confirm_username": "nope"}, headers=headers
    )
    assert wrong.status_code == 400, wrong.text

    ok = await client.post(
        f"/api/admin/data/users/{user_id}/quarantine", json={"confirm_username": "quarantineme"}, headers=headers
    )
    assert ok.status_code == 200, ok.text
    assert Path(ok.json()["export_path"]).is_file()

    overview = await client.get("/api/admin/data/overview", headers=headers)
    user_row = next(u for u in overview.json()["users"] if u["username"] == "quarantineme")
    assert user_row["notes"] == 0

    # Account itself must still exist and be able to log in.
    relogin = await client.post("/api/auth/login", data={"username": "quarantineme", "password": "password123"})
    assert relogin.status_code == 200, relogin.text


async def test_quarantine_returns_404_for_unknown_team_or_user(
    client: AsyncClient, admin_token: str, tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(settings, "quarantine_dir", tmp_path / "quarantine")
    headers = _auth(admin_token)
    resp = await client.post(
        "/api/admin/data/teams/999999/quarantine", json={"confirm_name": "whatever"}, headers=headers
    )
    assert resp.status_code == 404, resp.text
    resp = await client.post(
        "/api/admin/data/users/999999/quarantine", json={"confirm_username": "whatever"}, headers=headers
    )
    assert resp.status_code == 404, resp.text
