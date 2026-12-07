"""Integration tests for the quick-notes (Obsidian-style Markdown) API."""

from __future__ import annotations

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.asyncio


async def test_notes_require_auth(client: AsyncClient):
    resp = await client.get("/api/notes")
    assert resp.status_code == 401


async def test_create_list_and_get_note(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}

    create = await client.post(
        "/api/notes",
        json={
            "title": "GCP Project Switch",
            "content": "# Steps\n\n- run set_project.sh\n- confirm active project",
            "tags": "gcp, sre",
        },
        headers=headers,
    )
    assert create.status_code == 201, create.text
    note = create.json()
    assert note["title"] == "GCP Project Switch"
    assert note["tags"] == "gcp, sre"
    assert note["is_pinned"] is False

    listed = await client.get("/api/notes", headers=headers)
    assert listed.status_code == 200
    assert any(n["id"] == note["id"] for n in listed.json())

    fetched = await client.get(f"/api/notes/{note['id']}", headers=headers)
    assert fetched.status_code == 200
    assert fetched.json()["content"].startswith("# Steps")


async def test_create_note_defaults_untitled_when_blank(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.post("/api/notes", json={"title": "   "}, headers=headers)
    assert resp.status_code == 201, resp.text
    assert resp.json()["title"] == "Untitled"


async def test_update_note_partial_does_not_clobber_other_fields(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    create = await client.post(
        "/api/notes",
        json={"title": "Freeze notes", "content": "initial content", "tags": "freeze"},
        headers=headers,
    )
    note_id = create.json()["id"]

    patch = await client.patch(f"/api/notes/{note_id}", json={"is_pinned": True}, headers=headers)
    assert patch.status_code == 200, patch.text
    updated = patch.json()
    assert updated["is_pinned"] is True
    assert updated["content"] == "initial content"
    assert updated["tags"] == "freeze"


async def test_pinned_notes_sort_first(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    await client.post("/api/notes", json={"title": "Unpinned"}, headers=headers)
    pinned = await client.post("/api/notes", json={"title": "Pinned", "is_pinned": True}, headers=headers)
    assert pinned.status_code == 201

    listed = await client.get("/api/notes", headers=headers)
    titles = [n["title"] for n in listed.json()]
    assert titles[0] == "Pinned"


async def test_search_matches_title_content_and_tags(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    await client.post(
        "/api/notes", json={"title": "Alpha", "content": "nothing special", "tags": "onboarding"}, headers=headers
    )
    await client.post(
        "/api/notes", json={"title": "Beta", "content": "mentions gcloud auth login", "tags": ""}, headers=headers
    )

    by_title = await client.get("/api/notes", params={"q": "Alpha"}, headers=headers)
    assert [n["title"] for n in by_title.json()] == ["Alpha"]

    by_content = await client.get("/api/notes", params={"q": "gcloud"}, headers=headers)
    assert [n["title"] for n in by_content.json()] == ["Beta"]

    by_tag = await client.get("/api/notes", params={"q": "onboarding"}, headers=headers)
    assert [n["title"] for n in by_tag.json()] == ["Alpha"]


async def test_delete_note(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    create = await client.post("/api/notes", json={"title": "Temp"}, headers=headers)
    note_id = create.json()["id"]

    deleted = await client.delete(f"/api/notes/{note_id}", headers=headers)
    assert deleted.status_code == 204

    missing = await client.get(f"/api/notes/{note_id}", headers=headers)
    assert missing.status_code == 404


async def test_get_missing_note_404(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.get("/api/notes/999999", headers=headers)
    assert resp.status_code == 404


async def test_reorder_notes_persists_manual_order(client: AsyncClient, admin_token: str):
    """Dragging a note re-ranks the list and the new order survives a reload."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    ids = []
    for title in ("One", "Two", "Three"):
        resp = await client.post("/api/notes", json={"title": title}, headers=headers)
        ids.append(resp.json()["id"])

    # Newest-first by default, since every position is still 0.
    listed = await client.get("/api/notes", headers=headers)
    assert [n["title"] for n in listed.json()] == ["Three", "Two", "One"]

    reordered = await client.put(
        "/api/notes/reorder",
        json=[
            {"note_id": ids[0], "position": 0},
            {"note_id": ids[1], "position": 1},
            {"note_id": ids[2], "position": 2},
        ],
        headers=headers,
    )
    assert reordered.status_code == 200

    listed = await client.get("/api/notes", headers=headers)
    assert [n["title"] for n in listed.json()] == ["One", "Two", "Three"]


async def test_reorder_notes_does_not_restamp_updated_at(client: AsyncClient, admin_token: str):
    """Reordering is not an edit - it must not make notes look freshly saved,
    because `updated_at` is both shown in the UI and used as the sort tiebreak."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    first = (await client.post("/api/notes", json={"title": "First"}, headers=headers)).json()
    second = (await client.post("/api/notes", json={"title": "Second"}, headers=headers)).json()

    await client.put(
        "/api/notes/reorder",
        json=[{"note_id": first["id"], "position": 0}, {"note_id": second["id"], "position": 1}],
        headers=headers,
    )

    after = {n["id"]: n for n in (await client.get("/api/notes", headers=headers)).json()}
    assert after[first["id"]]["updated_at"] == first["updated_at"]
    assert after[second["id"]]["updated_at"] == second["updated_at"]


async def test_reorder_notes_pinned_stay_above_unpinned(client: AsyncClient, admin_token: str):
    """Manual order applies within the pinned and unpinned runs; it can never
    lift an unpinned note above a pinned one."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    pinned = (await client.post("/api/notes", json={"title": "Pinned", "is_pinned": True}, headers=headers)).json()
    plain = (await client.post("/api/notes", json={"title": "Plain"}, headers=headers)).json()

    # Rank the unpinned note ahead of the pinned one; pinning must still win.
    await client.put(
        "/api/notes/reorder",
        json=[{"note_id": plain["id"], "position": 0}, {"note_id": pinned["id"], "position": 9}],
        headers=headers,
    )
    listed = await client.get("/api/notes", headers=headers)
    assert [n["title"] for n in listed.json()] == ["Pinned", "Plain"]


async def test_reorder_notes_rejects_duplicate_entries(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    note = (await client.post("/api/notes", json={"title": "Solo"}, headers=headers)).json()
    resp = await client.put(
        "/api/notes/reorder",
        json=[{"note_id": note["id"], "position": 0}, {"note_id": note["id"], "position": 1}],
        headers=headers,
    )
    assert resp.status_code == 400


async def test_reorder_notes_rejects_unknown_note_without_partial_writes(client: AsyncClient, admin_token: str):
    """An id the caller can't reach aborts the whole request - no note moves."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    a = (await client.post("/api/notes", json={"title": "A"}, headers=headers)).json()
    b = (await client.post("/api/notes", json={"title": "B"}, headers=headers)).json()
    before = [n["title"] for n in (await client.get("/api/notes", headers=headers)).json()]

    resp = await client.put(
        "/api/notes/reorder",
        json=[
            {"note_id": a["id"], "position": 0},
            {"note_id": 999999, "position": 1},
            {"note_id": b["id"], "position": 2},
        ],
        headers=headers,
    )
    assert resp.status_code == 404
    after = [n["title"] for n in (await client.get("/api/notes", headers=headers)).json()]
    assert after == before


async def test_reorder_route_does_not_shadow_note_id(client: AsyncClient, admin_token: str):
    """`/notes/reorder` is a literal path; PATCH/GET on a real id still work."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    note = (await client.post("/api/notes", json={"title": "Keep"}, headers=headers)).json()
    patched = await client.patch(f"/api/notes/{note['id']}", json={"title": "Kept"}, headers=headers)
    assert patched.status_code == 200
    assert patched.json()["title"] == "Kept"
