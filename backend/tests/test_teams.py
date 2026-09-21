"""Tests for the multi-team access control feature: team/membership CRUD,
and permission enforcement on task/recurring mutations (editor vs viewer
vs non-member vs site admin)."""

from __future__ import annotations

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.asyncio


async def _register(client: AsyncClient, admin_headers: dict, username: str, role: str) -> None:
    resp = await client.post(
        "/api/auth/users",
        json={"username": username, "password": "pw123456", "role": role},
        headers=admin_headers,
    )
    assert resp.status_code == 201, resp.text


async def _login(client: AsyncClient, username: str) -> dict:
    resp = await client.post("/api/auth/login", data={"username": username, "password": "pw123456"})
    assert resp.status_code == 200, resp.text
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


async def test_any_authenticated_user_can_list_teams(client: AsyncClient, admin_token: str, team_id: int):
    del team_id
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    await _register(client, admin_headers, "someviewer", "viewer")
    viewer_headers = await _login(client, "someviewer")

    resp = await client.get("/api/teams", headers=viewer_headers)
    assert resp.status_code == 200, resp.text
    keys = [t["key"] for t in resp.json()]
    assert "test-team" in keys


async def test_create_team_requires_admin(client: AsyncClient, admin_token: str):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    await _register(client, admin_headers, "opuser", "operator")
    operator_headers = await _login(client, "opuser")

    resp = await client.post("/api/teams", json={"key": "atsev2", "name": "ATSEv2"}, headers=operator_headers)
    assert resp.status_code == 403, resp.text

    resp = await client.post("/api/teams", json={"key": "atsev2", "name": "ATSEv2"}, headers=admin_headers)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["key"] == "atsev2"
    # Creating a team immediately grants the creating admin (and every other
    # admin) 'editor' membership, plus a 'viewer' row for every other
    # existing user - so member_count reflects all users, and the admin's
    # own role is 'editor' right away (also: a site admin can always edit
    # any team regardless of membership rows).
    assert body["member_count"] >= 1
    assert body["my_role"] == "editor"
    assert body["can_edit"] is True


async def test_create_team_duplicate_name_conflicts(client: AsyncClient, admin_token: str, team_id: int):
    del team_id
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    # Name comparison is case-insensitive; the fixture already created
    # "Test Team".
    resp = await client.post("/api/teams", json={"name": "test team"}, headers=admin_headers)
    assert resp.status_code == 409, resp.text


async def test_update_and_delete_team(client: AsyncClient, admin_token: str):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    created = await client.post("/api/teams", json={"key": "isell", "name": "ISELL"}, headers=admin_headers)
    assert created.status_code == 201, created.text
    tid = created.json()["id"]

    updated = await client.patch(
        f"/api/teams/{tid}", json={"description": "ISELL squad", "color": "#3366ff"}, headers=admin_headers
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["description"] == "ISELL squad"
    assert updated.json()["color"] == "#3366ff"

    deleted = await client.delete(f"/api/teams/{tid}", headers=admin_headers)
    assert deleted.status_code == 204, deleted.text

    listing = await client.get("/api/teams", headers=admin_headers)
    assert tid not in [t["id"] for t in listing.json()]


async def test_delete_team_refused_when_it_owns_tasks(client: AsyncClient, admin_token: str, team_id: int):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    task_resp = await client.post(
        "/api/tasks",
        json={"team_id": team_id, "app_name": "billing", "release_name": "R1", "title": "Some CR"},
        headers=admin_headers,
    )
    assert task_resp.status_code == 201, task_resp.text

    resp = await client.delete(f"/api/teams/{team_id}", headers=admin_headers)
    assert resp.status_code == 409, resp.text


async def test_membership_crud_and_role_update(client: AsyncClient, admin_token: str, team_id: int):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    await _register(client, admin_headers, "member1", "viewer")
    users_resp = await client.get("/api/auth/users", headers=admin_headers)
    assert users_resp.status_code == 200, users_resp.text
    member1 = next(u for u in users_resp.json() if u["username"] == "member1")

    # Registering a new user auto-grants them a default 'viewer' membership
    # on every existing team (see seed.ensure_default_viewer_memberships),
    # so member1 is already a member here - adding them again conflicts.
    dupe = await client.post(
        f"/api/teams/{team_id}/members",
        json={"user_id": member1["id"], "role": "viewer"},
        headers=admin_headers,
    )
    assert dupe.status_code == 409, dupe.text

    listed = await client.get(f"/api/teams/{team_id}/members", headers=admin_headers)
    assert listed.status_code == 200, listed.text
    existing_membership = next(m for m in listed.json() if m["user_id"] == member1["id"])
    assert existing_membership["role"] == "viewer"
    assert existing_membership["username"] == "member1"
    member_id = existing_membership["id"]

    promoted = await client.patch(
        f"/api/teams/{team_id}/members/{member_id}", json={"role": "editor"}, headers=admin_headers
    )
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["role"] == "editor"

    removed = await client.delete(f"/api/teams/{team_id}/members/{member_id}", headers=admin_headers)
    assert removed.status_code == 204, removed.text

    listed_again = await client.get(f"/api/teams/{team_id}/members", headers=admin_headers)
    assert member_id not in [m["id"] for m in listed_again.json()]


async def test_membership_mutations_require_admin(client: AsyncClient, admin_token: str, team_id: int):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    await _register(client, admin_headers, "notadmin", "operator")
    operator_headers = await _login(client, "notadmin")

    resp = await client.post(
        f"/api/teams/{team_id}/members", json={"user_id": 1, "role": "editor"}, headers=operator_headers
    )
    assert resp.status_code == 403, resp.text


async def test_team_editor_can_edit_but_viewer_and_nonmember_cannot(
    client: AsyncClient, admin_token: str, team_id: int
):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    await _register(client, admin_headers, "teameditor", "viewer")
    await _register(client, admin_headers, "teamviewer", "viewer")
    await _register(client, admin_headers, "outsider", "operator")

    users_resp = await client.get("/api/auth/users", headers=admin_headers)
    users = {u["username"]: u["id"] for u in users_resp.json()}

    # Every new user already gets a default 'viewer' membership on this team
    # (see seed.ensure_default_viewer_memberships), so "teameditor" and
    # "teamviewer" are already members - promote teameditor to 'editor' via
    # the existing membership row. "outsider" stays a (default) viewer too,
    # but is never promoted, so they can view but never edit.
    members_resp = await client.get(f"/api/teams/{team_id}/members", headers=admin_headers)
    editor_membership_id = next(m["id"] for m in members_resp.json() if m["user_id"] == users["teameditor"])
    await client.patch(
        f"/api/teams/{team_id}/members/{editor_membership_id}",
        json={"role": "editor"},
        headers=admin_headers,
    )

    editor_headers = await _login(client, "teameditor")
    viewer_headers = await _login(client, "teamviewer")
    outsider_headers = await _login(client, "outsider")

    # Team editor can create a task for their team.
    created = await client.post(
        "/api/tasks",
        json={"team_id": team_id, "app_name": "checkout", "release_name": "R1", "title": "Editor task"},
        headers=editor_headers,
    )
    assert created.status_code == 201, created.text
    task_id = created.json()["id"]

    # Team viewer (member, but not editor) cannot edit.
    denied_viewer = await client.patch(
        f"/api/tasks/{task_id}", json={"title": "Viewer edit attempt"}, headers=viewer_headers
    )
    assert denied_viewer.status_code == 403, denied_viewer.text

    # Non-member cannot edit either, even with a higher global role.
    denied_outsider = await client.patch(
        f"/api/tasks/{task_id}", json={"title": "Outsider edit attempt"}, headers=outsider_headers
    )
    assert denied_outsider.status_code == 403, denied_outsider.text

    # But everyone (viewer + outsider) can still *view* the task/calendar.
    viewer_list = await client.get("/api/tasks", headers=viewer_headers)
    assert viewer_list.status_code == 200, viewer_list.text
    outsider_list = await client.get("/api/tasks", headers=outsider_headers)
    assert outsider_list.status_code == 200, outsider_list.text

    # The team editor can edit their own task.
    editor_edit = await client.patch(f"/api/tasks/{task_id}", json={"title": "Editor edit ok"}, headers=editor_headers)
    assert editor_edit.status_code == 200, editor_edit.text
    assert editor_edit.json()["title"] == "Editor edit ok"

    # Site admin can always edit, regardless of membership.
    admin_edit = await client.patch(f"/api/tasks/{task_id}", json={"title": "Admin override"}, headers=admin_headers)
    assert admin_edit.status_code == 200, admin_edit.text


async def test_recurring_train_permission_follows_team_editor_role(client: AsyncClient, admin_token: str, team_id: int):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    await _register(client, admin_headers, "trainviewer", "viewer")
    users_resp = await client.get("/api/auth/users", headers=admin_headers)
    trainviewer_id = next(u["id"] for u in users_resp.json() if u["username"] == "trainviewer")
    await client.post(
        f"/api/teams/{team_id}/members",
        json={"user_id": trainviewer_id, "role": "viewer"},
        headers=admin_headers,
    )
    viewer_headers = await _login(client, "trainviewer")

    created = await client.post(
        "/api/recurring",
        json={
            "team_id": team_id,
            "key": "perm-train",
            "title_template": "Perm R{n}",
            "first_rule": {"effective_from": "2026-01-05", "interval_weeks": 2},
        },
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text

    denied = await client.patch("/api/recurring/perm-train", json={"owner": "should-fail"}, headers=viewer_headers)
    assert denied.status_code == 403, denied.text

    allowed = await client.patch("/api/recurring/perm-train", json={"owner": "admin-ok"}, headers=admin_headers)
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["owner"] == "admin-ok"


async def test_editor_of_one_team_cannot_edit_a_different_teams_task(
    client: AsyncClient, admin_token: str, team_id: int
):
    """Being an 'editor' on team A grants no edit rights on team B's tasks -
    membership is scoped per-team, not global."""
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    await _register(client, admin_headers, "legacyeditor", "operator")
    users_resp = await client.get("/api/auth/users", headers=admin_headers)
    legacy_user_id = next(u["id"] for u in users_resp.json() if u["username"] == "legacyeditor")
    await client.post(
        f"/api/teams/{team_id}/members",
        json={"user_id": legacy_user_id, "role": "editor"},
        headers=admin_headers,
    )
    editor_headers = await _login(client, "legacyeditor")

    # Create a task under a *different*, unrelated team the operator has no access to.
    other_team = await client.post("/api/teams", json={"key": "other-team", "name": "Other"}, headers=admin_headers)
    other_team_id = other_team.json()["id"]
    created = await client.post(
        "/api/tasks",
        json={"team_id": other_team_id, "app_name": "unrelated-app", "release_name": "R1", "title": "Other team task"},
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    task_id = created.json()["id"]

    denied = await client.patch(f"/api/tasks/{task_id}", json={"title": "hijack attempt"}, headers=editor_headers)
    assert denied.status_code == 403, denied.text


async def test_revoking_editor_access_immediately_denies_further_edits(
    client: AsyncClient, admin_token: str, team_id: int
):
    """The exact scenario reported: grant editor, confirm they can edit,
    revoke back to viewer, then confirm the very next request from that
    same (still logged in, same JWT) user is denied - proving the team-role
    check is re-evaluated fresh from the DB on every request rather than
    cached anywhere (JWT, session, etc.) once granted."""
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    await _register(client, admin_headers, "revokee", "viewer")
    users_resp = await client.get("/api/auth/users", headers=admin_headers)
    revokee_id = next(u["id"] for u in users_resp.json() if u["username"] == "revokee")

    members_resp = await client.get(f"/api/teams/{team_id}/members", headers=admin_headers)
    membership_id = next(m["id"] for m in members_resp.json() if m["user_id"] == revokee_id)

    # Grant editor access.
    grant = await client.patch(
        f"/api/teams/{team_id}/members/{membership_id}", json={"role": "editor"}, headers=admin_headers
    )
    assert grant.status_code == 200, grant.text
    assert grant.json()["role"] == "editor"

    revokee_headers = await _login(client, "revokee")

    created = await client.post(
        "/api/tasks",
        json={"team_id": team_id, "app_name": "revoke-app", "release_name": "R1", "title": "Editable while editor"},
        headers=revokee_headers,
    )
    assert created.status_code == 201, created.text
    task_id = created.json()["id"]

    # Revoke back to viewer.
    revoke = await client.patch(
        f"/api/teams/{team_id}/members/{membership_id}", json={"role": "viewer"}, headers=admin_headers
    )
    assert revoke.status_code == 200, revoke.text
    assert revoke.json()["role"] == "viewer"

    # Same user, same still-valid JWT, immediately tries to edit again.
    denied = await client.patch(
        f"/api/tasks/{task_id}", json={"title": "Should be denied now"}, headers=revokee_headers
    )
    assert denied.status_code == 403, denied.text

    # Deleting is denied too.
    denied_delete = await client.delete(f"/api/tasks/{task_id}", headers=revokee_headers)
    assert denied_delete.status_code == 403, denied_delete.text

    # Can still view.
    still_visible = await client.get("/api/tasks", headers=revokee_headers)
    assert still_visible.status_code == 200, still_visible.text


async def test_two_teams_can_each_create_a_task_under_the_same_shared_app_name(
    client: AsyncClient, admin_token: str, team_id: int
):
    """Regression test: the Calendar's "New task" flow always uses a
    shared, generic app_name ("General") + release_name ("Adhoc") for
    one-off tasks. Before AppEntity got a per-team unique constraint,
    whichever team created the first "General" task permanently owned
    that AppEntity row site-wide, and every other team's task creation
    404/409'd - "I could only add tasks to the first application". Both
    teams must be able to create their own "General" task independently."""
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    first = await client.post(
        "/api/tasks",
        json={"team_id": team_id, "app_name": "General", "release_name": "Adhoc", "title": "First team's task"},
        headers=admin_headers,
    )
    assert first.status_code == 201, first.text

    other_team = await client.post("/api/teams", json={"key": "second-team", "name": "Second"}, headers=admin_headers)
    other_team_id = other_team.json()["id"]

    second = await client.post(
        "/api/tasks",
        json={"team_id": other_team_id, "app_name": "General", "release_name": "Adhoc", "title": "Second team's task"},
        headers=admin_headers,
    )
    assert second.status_code == 201, second.text
    assert second.json()["team_id"] == other_team_id

    # Each team only sees its own "General" task.
    first_team_tasks = await client.get("/api/tasks", params={"team_id": team_id}, headers=admin_headers)
    assert [t["title"] for t in first_team_tasks.json()] == ["First team's task"]
    second_team_tasks = await client.get("/api/tasks", params={"team_id": other_team_id}, headers=admin_headers)
    assert [t["title"] for t in second_team_tasks.json()] == ["Second team's task"]


async def test_task_positions_are_scoped_per_team(client: AsyncClient, admin_token: str, team_id: int):
    """`position` orders the cards inside one day cell of one team's
    calendar. Every position helper used to query across *all* teams, so
    creating or dragging a task in team A silently renumbered team B's
    tasks on the same date - cards jumping around on a calendar nobody
    had touched."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    other = await client.post("/api/teams", json={"key": "pos-team", "name": "Positions"}, headers=headers)
    other_id = other.json()["id"]
    day = "2026-03-11"

    async def make(team: int, title: str) -> dict:
        resp = await client.post(
            "/api/tasks",
            json={
                "team_id": team,
                "app_name": "General",
                "release_name": "Adhoc",
                "title": title,
                "scheduled_date": day,
            },
            headers=headers,
        )
        assert resp.status_code == 201, resp.text
        return resp.json()

    a1 = await make(team_id, "A1")
    a2 = await make(team_id, "A2")
    b1 = await make(other_id, "B1")
    b2 = await make(other_id, "B2")

    # Each team's day starts at position 0 - they are independent lists.
    assert [a1["position"], a2["position"]] == [0, 1]
    assert [b1["position"], b2["position"]] == [0, 1]

    # Reordering one team's day must leave the other team's untouched.
    resp = await client.put(
        "/api/tasks/reorder",
        json=[{"id": a2["id"], "position": 0}, {"id": a1["id"], "position": 1}],
        headers=headers,
    )
    assert resp.status_code == 200, resp.text

    others = await client.get("/api/tasks", params={"team_id": other_id}, headers=headers)
    by_title = {task["title"]: task for task in others.json()}
    assert by_title["B1"]["position"] == 0
    assert by_title["B2"]["position"] == 1


async def test_reorder_rejects_tasks_from_two_different_teams(client: AsyncClient, admin_token: str, team_id: int):
    headers = {"Authorization": f"Bearer {admin_token}"}
    other = await client.post("/api/teams", json={"key": "mixed-team", "name": "Mixed"}, headers=headers)
    other_id = other.json()["id"]

    mine = await client.post(
        "/api/tasks",
        json={"team_id": team_id, "app_name": "General", "release_name": "Adhoc", "title": "mine"},
        headers=headers,
    )
    theirs = await client.post(
        "/api/tasks",
        json={"team_id": other_id, "app_name": "General", "release_name": "Adhoc", "title": "theirs"},
        headers=headers,
    )

    resp = await client.put(
        "/api/tasks/reorder",
        json=[
            {"id": mine.json()["id"], "position": 0},
            {"id": theirs.json()["id"], "position": 1},
        ],
        headers=headers,
    )
    assert resp.status_code == 400
