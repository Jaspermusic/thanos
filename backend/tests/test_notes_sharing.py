"""Coverage for personal vs. team-shared notes (`Note.team_id`).

Access model under test: a personal note is visible only to its author; a
team note is readable AND writable by every *editor* of that team (plus
site admins), but never by mere team viewers - everyone is a viewer of
every team by default, so including them would expose every note to
everyone.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.asyncio


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _register(client: AsyncClient, admin_headers: dict, username: str) -> int:
    resp = await client.post(
        "/api/auth/users",
        json={"username": username, "password": "pw123456", "role": "operator"},
        headers=admin_headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _login(client: AsyncClient, username: str) -> dict:
    resp = await client.post("/api/auth/login", data={"username": username, "password": "pw123456"})
    assert resp.status_code == 200, resp.text
    return _auth(resp.json()["access_token"])


async def _set_role(client: AsyncClient, admin_headers: dict, team_id: int, user_id: int, role: str) -> None:
    """Give a user a specific role on a team, whether or not creating the
    team already auto-added them as a viewer."""
    members = await client.get(f"/api/teams/{team_id}/members", headers=admin_headers)
    assert members.status_code == 200, members.text
    existing = next((m for m in members.json() if m["user_id"] == user_id), None)
    if existing is None:
        resp = await client.post(
            f"/api/teams/{team_id}/members",
            json={"user_id": user_id, "role": role},
            headers=admin_headers,
        )
        assert resp.status_code == 201, resp.text
    else:
        resp = await client.patch(
            f"/api/teams/{team_id}/members/{existing['id']}",
            json={"role": role},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text


async def test_new_notes_are_personal_and_private(client: AsyncClient, admin_token: str):
    admin_headers = _auth(admin_token)
    await _register(client, admin_headers, "alice")
    alice = await _login(client, "alice")

    created = await client.post("/api/notes", json={"title": "My private note"}, headers=alice)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["team_id"] is None
    assert body["is_owner"] is True

    # Even a site admin doesn't see other people's personal notes in their
    # own Notes page - it's a private workspace, not an admin-visible store.
    admin_list = await client.get("/api/notes", headers=admin_headers)
    assert "My private note" not in [n["title"] for n in admin_list.json()]

    denied = await client.get(f"/api/notes/{body['id']}", headers=admin_headers)
    assert denied.status_code == 404, denied.text


async def test_team_editors_share_notes_but_viewers_never_see_them(client: AsyncClient, admin_token: str, team_id: int):
    admin_headers = _auth(admin_token)
    author_id = await _register(client, admin_headers, "author")
    mate_id = await _register(client, admin_headers, "teammate")
    outsider_id = await _register(client, admin_headers, "outsider")

    await _set_role(client, admin_headers, team_id, author_id, "editor")
    await _set_role(client, admin_headers, team_id, mate_id, "editor")
    await _set_role(client, admin_headers, team_id, outsider_id, "viewer")

    author = await _login(client, "author")
    mate = await _login(client, "teammate")
    outsider = await _login(client, "outsider")

    created = await client.post("/api/notes", json={"title": "Release runbook", "team_id": team_id}, headers=author)
    assert created.status_code == 201, created.text
    note = created.json()
    assert note["team_id"] == team_id
    assert note["team_name"] == "Test Team"
    assert note["owner_username"] == "author"

    # A fellow editor sees it, and it is reported as somebody else's note.
    mate_list = await client.get("/api/notes", headers=mate)
    shared = next(n for n in mate_list.json() if n["id"] == note["id"])
    assert shared["is_owner"] is False
    assert shared["owner_username"] == "author"

    # ...and can actually edit and save it.
    edited = await client.patch(f"/api/notes/{note['id']}", json={"content": "step 1: raise the CR"}, headers=mate)
    assert edited.status_code == 200, edited.text
    assert edited.json()["content"] == "step 1: raise the CR"

    # A team *viewer* gets nothing at all.
    assert note["id"] not in [n["id"] for n in (await client.get("/api/notes", headers=outsider)).json()]
    assert (await client.get(f"/api/notes/{note['id']}", headers=outsider)).status_code == 404
    blocked = await client.patch(f"/api/notes/{note['id']}", json={"content": "nope"}, headers=outsider)
    assert blocked.status_code == 404, blocked.text


async def test_sharing_and_unsharing_an_existing_note(client: AsyncClient, admin_token: str, team_id: int):
    admin_headers = _auth(admin_token)
    author_id = await _register(client, admin_headers, "sharer")
    mate_id = await _register(client, admin_headers, "sharemate")
    await _set_role(client, admin_headers, team_id, author_id, "editor")
    await _set_role(client, admin_headers, team_id, mate_id, "editor")
    author = await _login(client, "sharer")
    mate = await _login(client, "sharemate")

    note_id = (await client.post("/api/notes", json={"title": "Draft"}, headers=author)).json()["id"]
    assert note_id not in [n["id"] for n in (await client.get("/api/notes", headers=mate)).json()]

    shared = await client.patch(f"/api/notes/{note_id}", json={"team_id": team_id}, headers=author)
    assert shared.status_code == 200, shared.text
    assert shared.json()["team_id"] == team_id
    assert note_id in [n["id"] for n in (await client.get("/api/notes", headers=mate)).json()]

    # A teammate may edit it but must not be able to yank it out of the team.
    hijack = await client.patch(f"/api/notes/{note_id}", json={"team_id": None}, headers=mate)
    assert hijack.status_code == 403, hijack.text

    unshared = await client.patch(f"/api/notes/{note_id}", json={"team_id": None}, headers=author)
    assert unshared.status_code == 200, unshared.text
    assert unshared.json()["team_id"] is None
    assert note_id not in [n["id"] for n in (await client.get("/api/notes", headers=mate)).json()]


async def test_cannot_share_with_a_team_you_only_view(client: AsyncClient, admin_token: str, team_id: int):
    admin_headers = _auth(admin_token)
    user_id = await _register(client, admin_headers, "justaviewer")
    await _set_role(client, admin_headers, team_id, user_id, "viewer")
    viewer = await _login(client, "justaviewer")

    denied = await client.post("/api/notes", json={"title": "Nope", "team_id": team_id}, headers=viewer)
    assert denied.status_code == 403, denied.text

    note_id = (await client.post("/api/notes", json={"title": "Mine"}, headers=viewer)).json()["id"]
    denied2 = await client.patch(f"/api/notes/{note_id}", json={"team_id": team_id}, headers=viewer)
    assert denied2.status_code == 403, denied2.text


async def test_only_the_author_can_delete_a_team_note(client: AsyncClient, admin_token: str, team_id: int):
    admin_headers = _auth(admin_token)
    author_id = await _register(client, admin_headers, "owner1")
    mate_id = await _register(client, admin_headers, "mate1")
    await _set_role(client, admin_headers, team_id, author_id, "editor")
    await _set_role(client, admin_headers, team_id, mate_id, "editor")
    author = await _login(client, "owner1")
    mate = await _login(client, "mate1")

    note_id = (await client.post("/api/notes", json={"title": "Shared", "team_id": team_id}, headers=author)).json()[
        "id"
    ]

    assert (await client.delete(f"/api/notes/{note_id}", headers=mate)).status_code == 403
    assert (await client.delete(f"/api/notes/{note_id}", headers=author)).status_code == 204


async def test_concurrent_edits_conflict_instead_of_overwriting(client: AsyncClient, admin_token: str, team_id: int):
    admin_headers = _auth(admin_token)
    a_id = await _register(client, admin_headers, "racer1")
    b_id = await _register(client, admin_headers, "racer2")
    await _set_role(client, admin_headers, team_id, a_id, "editor")
    await _set_role(client, admin_headers, team_id, b_id, "editor")
    racer1 = await _login(client, "racer1")
    racer2 = await _login(client, "racer2")

    created = (await client.post("/api/notes", json={"title": "Race", "team_id": team_id}, headers=racer1)).json()
    based_on = created["updated_at"]

    first = await client.patch(
        f"/api/notes/{created['id']}",
        json={"content": "racer1 was here", "expected_updated_at": based_on},
        headers=racer1,
    )
    assert first.status_code == 200, first.text

    # racer2 still holds the pre-edit timestamp, so their save is rejected
    # rather than silently wiping out racer1's text.
    conflict = await client.patch(
        f"/api/notes/{created['id']}",
        json={"content": "racer2 was here", "expected_updated_at": based_on},
        headers=racer2,
    )
    assert conflict.status_code == 409, conflict.text

    still = await client.get(f"/api/notes/{created['id']}", headers=racer1)
    assert still.json()["content"] == "racer1 was here"

    # Omitting the token is the explicit "overwrite anyway" path.
    forced = await client.patch(f"/api/notes/{created['id']}", json={"content": "racer2 wins"}, headers=racer2)
    assert forced.status_code == 200, forced.text


async def test_personal_notes_never_conflict(client: AsyncClient, admin_token: str):
    """The concurrency check is scoped to shared notes - a personal note has
    exactly one possible writer, so a stale token must not block them."""
    admin_headers = _auth(admin_token)
    await _register(client, admin_headers, "solo")
    solo = await _login(client, "solo")

    created = (await client.post("/api/notes", json={"title": "Solo"}, headers=solo)).json()
    first = await client.patch(
        f"/api/notes/{created['id']}",
        json={"content": "one", "expected_updated_at": created["updated_at"]},
        headers=solo,
    )
    assert first.status_code == 200, first.text
    second = await client.patch(
        f"/api/notes/{created['id']}",
        json={"content": "two", "expected_updated_at": created["updated_at"]},
        headers=solo,
    )
    assert second.status_code == 200, second.text


async def test_multi_team_user_gets_one_combined_team_list(client: AsyncClient, admin_token: str, team_id: int):
    admin_headers = _auth(admin_token)
    second = await client.post("/api/teams", json={"key": "isell", "name": "ISELL"}, headers=admin_headers)
    assert second.status_code == 201, second.text
    second_id = second.json()["id"]

    user_id = await _register(client, admin_headers, "multi")
    await _set_role(client, admin_headers, team_id, user_id, "editor")
    await _set_role(client, admin_headers, second_id, user_id, "editor")
    multi = await _login(client, "multi")

    await client.post("/api/notes", json={"title": "A note", "team_id": team_id}, headers=multi)
    await client.post("/api/notes", json={"title": "I note", "team_id": second_id}, headers=multi)
    await client.post("/api/notes", json={"title": "P note"}, headers=multi)

    all_notes = (await client.get("/api/notes", headers=multi)).json()
    assert {n["title"] for n in all_notes} == {"A note", "I note", "P note"}

    team_only = (await client.get("/api/notes", params={"scope": "team"}, headers=multi)).json()
    assert {n["title"] for n in team_only} == {"A note", "I note"}
    assert {n["team_name"] for n in team_only} == {"Test Team", "ISELL"}

    personal_only = (await client.get("/api/notes", params={"scope": "personal"}, headers=multi)).json()
    assert {n["title"] for n in personal_only} == {"P note"}


async def test_losing_editor_access_revokes_team_notes(client: AsyncClient, admin_token: str, team_id: int):
    """Notes reuse the calendar's team-editor permission, so demoting
    someone must also cut off the team's notes - there's only one switch."""
    admin_headers = _auth(admin_token)
    user_id = await _register(client, admin_headers, "demoted")
    await _set_role(client, admin_headers, team_id, user_id, "editor")
    member = await _login(client, "demoted")

    note_id = (await client.post("/api/notes", json={"title": "Team doc", "team_id": team_id}, headers=member)).json()[
        "id"
    ]
    assert (await client.get(f"/api/notes/{note_id}", headers=member)).status_code == 200

    await _set_role(client, admin_headers, team_id, user_id, "viewer")
    assert (await client.get(f"/api/notes/{note_id}", headers=member)).status_code == 404
    assert note_id not in [n["id"] for n in (await client.get("/api/notes", headers=member)).json()]
