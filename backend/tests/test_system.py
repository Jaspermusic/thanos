"""Coverage for the /api/system endpoints backing the Dashboard page."""

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.asyncio


async def test_system_status_requires_auth(client: AsyncClient):
    resp = await client.get("/api/system/status")
    assert resp.status_code == 401


async def test_system_status_shape(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.get("/api/system/status", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert "uptime_seconds" in body
    assert "memory_mb" in body
    assert set(body["counts"].keys()) == {
        "tasks",
        "recurring_trains",
        "freeze_windows",
        "todo_folders",
        "todo_items",
    }
    assert "freeze_sync" in body
    assert set(body["db_backup"].keys()) == {"count", "latest_file", "latest_at"}


async def test_system_history_requires_auth(client: AsyncClient):
    resp = await client.get("/api/system/history")
    assert resp.status_code == 401


async def test_system_history_records_requests(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    # Any prior request in this test session (including the login call that
    # produced admin_token) should already have populated at least one bucket.
    await client.get("/api/system/status", headers=headers)
    resp = await client.get("/api/system/history", headers=headers)
    assert resp.status_code == 200
    history = resp.json()
    assert isinstance(history, list)
    assert len(history) >= 1
    assert set(history[0].keys()) == {"minute", "requests", "errors"}


async def test_dashboard_counts_are_scoped_to_the_user(client: AsyncClient, admin_token: str, team_id: int):
    """The Dashboard must not show every user the same numbers.

    To-do counts are personal, and task/train counts follow *editor*
    membership (plain viewer membership is auto-granted to everyone, so it
    would scope to nothing useful). Admins keep the full view.
    """
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    # Admin owns a to-do folder with one item.
    folder = await client.post("/api/todo/folders", json={"name": "Admin list"}, headers=admin_headers)
    assert folder.status_code in (200, 201), folder.text
    item = await client.post(
        "/api/todo/items",
        json={"folder_id": folder.json()["id"], "title": "admin task"},
        headers=admin_headers,
    )
    assert item.status_code in (200, 201), item.text

    admin_counts = (await client.get("/api/system/status", headers=admin_headers)).json()["counts"]
    assert admin_counts["todo_folders"] >= 1
    assert admin_counts["todo_items"] >= 1

    # A brand-new user is a viewer of every team and owns no to-dos.
    created = await client.post(
        "/api/auth/users",
        json={"username": "dashuser", "password": "Str0ngPassw0rd!", "email": "d@x.com"},
        headers=admin_headers,
    )
    assert created.status_code in (200, 201), created.text
    login = await client.post(
        "/api/auth/login",
        data={"username": "dashuser", "password": "Str0ngPassw0rd!"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    user_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    user_counts = (await client.get("/api/system/status", headers=user_headers)).json()["counts"]
    # The admin's private to-do workspace must not leak into their numbers.
    assert user_counts["todo_folders"] == 0
    assert user_counts["todo_items"] == 0
    # Freeze windows stay global - they are the ServiceNow calendar, not
    # anyone's application data.
    assert user_counts["freeze_windows"] == admin_counts["freeze_windows"]


async def test_task_counts_follow_editor_membership(client: AsyncClient, admin_token: str, team_id: int):
    """Task/train counts are scoped to the applications a user edits.

    Two applications exist so the numbers can actually discriminate: an
    admin sees both tasks, an editor of one application sees only its own,
    and a pure viewer (which every new account is, on every team) falls
    back to totals rather than a misleading wall of zeroes.
    """
    ah = {"Authorization": f"Bearer {admin_token}"}
    t = await client.post(
        "/api/tasks",
        json={"team_id": team_id, "app_name": "ATSEv2", "release_name": "R1", "title": "deploy"},
        headers=ah,
    )
    assert t.status_code in (200, 201), t.text

    # A SECOND application the user will have no editor access to - without
    # this the counts are indistinguishable and the test proves nothing.
    other = await client.post("/api/teams", json={"name": "OtherApp"}, headers=ah)
    assert other.status_code in (200, 201), other.text
    other_id = other.json()["id"]
    t2 = await client.post(
        "/api/tasks",
        json={"team_id": other_id, "app_name": "OtherApp", "release_name": "R9", "title": "other deploy"},
        headers=ah,
    )
    assert t2.status_code in (200, 201), t2.text

    admin_counts = (await client.get("/api/system/status", headers=ah)).json()["counts"]
    assert admin_counts["tasks"] == 2, admin_counts

    await client.post(
        "/api/auth/users",
        json={"username": "scopeuser", "password": "Str0ngPassw0rd!", "email": "s@x.com"},
        headers=ah,
    )
    login = await client.post(
        "/api/auth/login",
        data={"username": "scopeuser", "password": "Str0ngPassw0rd!"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    uh = {"Authorization": f"Bearer {login.json()['access_token']}"}

    # Viewer everywhere, editor nowhere -> falls back to totals (not zeroes).
    viewer_counts = (await client.get("/api/system/status", headers=uh)).json()["counts"]
    assert viewer_counts["tasks"] == admin_counts["tasks"], "pure viewer should see totals, not zeroes"

    # Promote to editor on the team -> now scoped to that team.
    members = (await client.get(f"/api/teams/{team_id}/members", headers=ah)).json()
    me = [m for m in members if m["username"] == "scopeuser"][0]
    r = await client.patch(f"/api/teams/{team_id}/members/{me['id']}", json={"role": "editor"}, headers=ah)
    assert r.status_code == 200, r.text

    editor_counts = (await client.get("/api/system/status", headers=uh)).json()["counts"]
    assert editor_counts["tasks"] == 1, f"editor of one app should see only its task: {editor_counts}"
