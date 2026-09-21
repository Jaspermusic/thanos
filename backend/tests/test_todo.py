from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(autouse=True)
async def todo_setup(client: AsyncClient):
    from app.database import Base, engine
    from app.main import app
    from app.models import todo as todo_models
    from app.routers import todo

    del todo_models

    if not any(getattr(route, "path", "").startswith("/api/todo") for route in app.router.routes):
        app.include_router(todo.router)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def test_create_folder_defaults_active_and_filtering(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}

    active = await client.post(
        "/api/todo/folders",
        json={"name": "Inbox", "color": "#4fb8c9", "parent_id": 999},
        headers=headers,
    )
    assert active.status_code == 201, active.text
    active_folder = active.json()
    assert active_folder["state"] == "active"
    assert active_folder["position"] == 0
    assert active_folder["parent_id"] is None
    assert active_folder["pending_item_count"] == 0

    archived = await client.post(
        "/api/todo/folders",
        json={"name": "Archive Bin", "color": "#8b7bc4", "state": "archived"},
        headers=headers,
    )
    assert archived.status_code == 201, archived.text

    all_folders = await client.get("/api/todo/folders", headers=headers)
    assert all_folders.status_code == 200
    assert [folder["name"] for folder in all_folders.json()] == ["Inbox", "Archive Bin"]

    only_active = await client.get("/api/todo/folders?state=active", headers=headers)
    assert only_active.status_code == 200
    assert [folder["name"] for folder in only_active.json()] == ["Inbox"]

    only_archived = await client.get("/api/todo/folders?state=archived", headers=headers)
    assert only_archived.status_code == 200
    assert [folder["name"] for folder in only_archived.json()] == ["Archive Bin"]


async def test_folder_parent_ids_are_flattened_on_create_update_and_migration(client: AsyncClient, admin_token: str):
    from app import database as db_module

    headers = {"Authorization": f"Bearer {admin_token}"}

    root = (await client.post("/api/todo/folders", json={"name": "Root"}, headers=headers)).json()
    child_resp = await client.post(
        "/api/todo/folders",
        json={"name": "Child", "parent_id": root["id"], "state": "completed"},
        headers=headers,
    )
    assert child_resp.status_code == 201, child_resp.text
    child = child_resp.json()
    assert child["parent_id"] is None
    assert child["state"] == "completed"

    updated = await client.patch(
        f"/api/todo/folders/{child['id']}",
        json={"parent_id": root["id"]},
        headers=headers,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["parent_id"] is None

    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO todo_folders (id, parent_id, name, color, state, position, created_at)
                VALUES (500, NULL, 'Legacy Root', '', 'active', 0, CURRENT_TIMESTAMP),
                       (501, 500, 'Legacy Child', '', 'active', 1, CURRENT_TIMESTAMP)
                """
            )
        )

    await db_module.init_db()

    folders = (await client.get("/api/todo/folders", headers=headers)).json()
    legacy_root = next(folder for folder in folders if folder["id"] == 500)
    legacy_child = next(folder for folder in folders if folder["id"] == 501)
    assert legacy_root["parent_id"] is None
    assert legacy_child["parent_id"] is None


async def test_folder_state_transitions_and_counts(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}

    folder = (await client.post("/api/todo/folders", json={"name": "Sprint"}, headers=headers)).json()
    done_item = (
        await client.post(
            "/api/todo/items",
            json={"folder_id": folder["id"], "title": "Done task"},
            headers=headers,
        )
    ).json()
    await client.post(
        "/api/todo/items",
        json={"folder_id": folder["id"], "title": "Open task"},
        headers=headers,
    )
    await client.patch(f"/api/todo/items/{done_item['id']}", json={"done": True}, headers=headers)

    completed = await client.patch(f"/api/todo/folders/{folder['id']}", json={"state": "completed"}, headers=headers)
    assert completed.status_code == 200
    assert completed.json()["state"] == "completed"
    assert completed.json()["item_count"] == 2
    assert completed.json()["direct_item_count"] == 2
    assert completed.json()["pending_item_count"] == 1

    completed_list = await client.get("/api/todo/folders?state=completed", headers=headers)
    assert completed_list.status_code == 200
    assert [entry["id"] for entry in completed_list.json()] == [folder["id"]]

    reactivated = await client.patch(f"/api/todo/folders/{folder['id']}", json={"state": "active"}, headers=headers)
    assert reactivated.status_code == 200
    assert reactivated.json()["state"] == "active"


async def test_update_move_reorder_and_delete_item(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}

    backlog = (await client.post("/api/todo/folders", json={"name": "Backlog"}, headers=headers)).json()
    focus = (await client.post("/api/todo/folders", json={"name": "Focus"}, headers=headers)).json()

    first = (
        await client.post("/api/todo/items", json={"folder_id": backlog["id"], "title": "First task"}, headers=headers)
    ).json()
    second = (
        await client.post("/api/todo/items", json={"folder_id": backlog["id"], "title": "Second task"}, headers=headers)
    ).json()

    reordered = await client.patch(f"/api/todo/items/{second['id']}", json={"position": 0}, headers=headers)
    assert reordered.status_code == 200, reordered.text
    bumped = await client.patch(f"/api/todo/items/{first['id']}", json={"position": 1}, headers=headers)
    assert bumped.status_code == 200, bumped.text

    ordered = await client.get(f"/api/todo/items?folder_id={backlog['id']}", headers=headers)
    assert ordered.status_code == 200
    assert [entry["id"] for entry in ordered.json()] == [second["id"], first["id"]]

    moved = await client.patch(
        f"/api/todo/items/{second['id']}",
        json={
            "folder_id": focus["id"],
            "title": "Updated second task",
            "notes": "ship today",
            "deadline": "2026-08-02",
            "done": True,
            "is_favorite": True,
            "position": 0,
        },
        headers=headers,
    )
    assert moved.status_code == 200, moved.text
    updated = moved.json()
    assert updated["folder_id"] == focus["id"]
    assert updated["title"] == "Updated second task"
    assert updated["notes"] == "ship today"
    assert updated["deadline"] == "2026-08-02"
    assert updated["done"] is True
    assert updated["is_favorite"] is True

    deleted = await client.delete(f"/api/todo/items/{first['id']}", headers=headers)
    assert deleted.status_code == 204
    remaining = await client.get(f"/api/todo/items?folder_id={backlog['id']}", headers=headers)
    assert remaining.status_code == 200
    assert remaining.json() == []


async def test_reorder_flat_folders_and_delete_folder_cascades_items(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}

    first = (await client.post("/api/todo/folders", json={"name": "First"}, headers=headers)).json()
    second = (await client.post("/api/todo/folders", json={"name": "Second"}, headers=headers)).json()
    third = (await client.post("/api/todo/folders", json={"name": "Third"}, headers=headers)).json()

    reorder_resp = await client.put(
        "/api/todo/folders/reorder",
        json=[
            {"folder_id": first["id"], "parent_id": None, "position": 2},
            {"folder_id": second["id"], "parent_id": None, "position": 0},
            {"folder_id": third["id"], "parent_id": None, "position": 1},
        ],
        headers=headers,
    )
    assert reorder_resp.status_code == 200, reorder_resp.text
    ordered = reorder_resp.json()
    assert [folder["id"] for folder in ordered] == [second["id"], third["id"], first["id"]]
    assert all(folder["parent_id"] is None for folder in ordered)

    nested_attempt = await client.put(
        "/api/todo/folders/reorder",
        json=[{"folder_id": second["id"], "parent_id": first["id"], "position": 0}],
        headers=headers,
    )
    assert nested_attempt.status_code == 400

    created_item = (
        await client.post("/api/todo/items", json={"folder_id": third["id"], "title": "Cascade me"}, headers=headers)
    ).json()
    assert created_item["folder_id"] == third["id"]

    deleted = await client.delete(f"/api/todo/folders/{third['id']}", headers=headers)
    assert deleted.status_code == 204

    items_after = await client.get(f"/api/todo/items?folder_id={third['id']}", headers=headers)
    assert items_after.status_code == 200
    assert items_after.json() == []


async def test_reorder_folders_empty_payload_returns_all(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}

    await client.post("/api/todo/folders", json={"name": "Alpha"}, headers=headers)
    await client.post("/api/todo/folders", json={"name": "Bravo"}, headers=headers)

    resp = await client.put("/api/todo/folders/reorder", json=[], headers=headers)
    assert resp.status_code == 200
    names = [folder["name"] for folder in resp.json()]
    assert "Alpha" in names
    assert "Bravo" in names


async def test_reorder_folders_partial_update(client: AsyncClient, admin_token: str):
    """Sending a subset of folders in the reorder payload only updates those."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    a = (await client.post("/api/todo/folders", json={"name": "A"}, headers=headers)).json()
    b = (await client.post("/api/todo/folders", json={"name": "B"}, headers=headers)).json()
    c = (await client.post("/api/todo/folders", json={"name": "C"}, headers=headers)).json()

    # Move only C to position 0 — A and B keep their original positions.
    resp = await client.put(
        "/api/todo/folders/reorder",
        json=[{"folder_id": c["id"], "parent_id": None, "position": 0}],
        headers=headers,
    )
    assert resp.status_code == 200
    result = resp.json()
    c_result = next(f for f in result if f["id"] == c["id"])
    assert c_result["position"] == 0

    # A and B unchanged
    a_result = next(f for f in result if f["id"] == a["id"])
    b_result = next(f for f in result if f["id"] == b["id"])
    assert a_result["position"] == a["position"]
    assert b_result["position"] == b["position"]


async def test_reorder_folders_persists_after_refetch(client: AsyncClient, admin_token: str):
    """Reorder should persist — a GET after reorder reflects the new order."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    f1 = (await client.post("/api/todo/folders", json={"name": "Persist1"}, headers=headers)).json()
    f2 = (await client.post("/api/todo/folders", json={"name": "Persist2"}, headers=headers)).json()
    f3 = (await client.post("/api/todo/folders", json={"name": "Persist3"}, headers=headers)).json()

    reorder = await client.put(
        "/api/todo/folders/reorder",
        json=[
            {"folder_id": f3["id"], "parent_id": None, "position": 0},
            {"folder_id": f1["id"], "parent_id": None, "position": 1},
            {"folder_id": f2["id"], "parent_id": None, "position": 2},
        ],
        headers=headers,
    )
    assert reorder.status_code == 200

    get_resp = await client.get("/api/todo/folders", headers=headers)
    assert get_resp.status_code == 200
    refetched = get_resp.json()

    order = {f["id"]: f["position"] for f in refetched}
    assert order[f3["id"]] == 0
    assert order[f1["id"]] == 1
    assert order[f2["id"]] == 2


async def test_reorder_folders_missing_folder_404(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}

    resp = await client.put(
        "/api/todo/folders/reorder",
        json=[{"folder_id": 999999, "parent_id": None, "position": 0}],
        headers=headers,
    )
    assert resp.status_code == 404
    headers = {"Authorization": f"Bearer {admin_token}"}

    release = (await client.post("/api/todo/folders", json={"name": "Release"}, headers=headers)).json()
    support = (await client.post("/api/todo/folders", json={"name": "Support"}, headers=headers)).json()

    match_a = (
        await client.post(
            "/api/todo/items",
            json={
                "folder_id": release["id"],
                "title": "Prepare release note",
                "notes": "include rollback plan",
                "is_favorite": True,
            },
            headers=headers,
        )
    ).json()
    match_b = (
        await client.post(
            "/api/todo/items",
            json={"folder_id": support["id"], "title": "Release follow-up", "notes": "ticket sweep"},
            headers=headers,
        )
    ).json()

    search = await client.get("/api/todo/search?q=release", headers=headers)
    assert search.status_code == 200, search.text
    results = search.json()
    assert [entry["id"] for entry in results[:2]] == [match_a["id"], match_b["id"]]
    assert [segment["name"] for segment in results[0]["folder_path"]] == ["Release"]
    assert results[0]["is_favorite"] is True

    favorite_toggle = await client.patch(
        f"/api/todo/items/{match_b['id']}",
        json={"is_favorite": True},
        headers=headers,
    )
    assert favorite_toggle.status_code == 200
    assert favorite_toggle.json()["is_favorite"] is True


async def test_missing_folder_and_item_ids_return_404(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}

    create_missing_folder = await client.post(
        "/api/todo/items", json={"folder_id": 9999, "title": "ghost"}, headers=headers
    )
    assert create_missing_folder.status_code == 404

    update_missing_folder = await client.patch("/api/todo/folders/9999", json={"name": "ghost"}, headers=headers)
    assert update_missing_folder.status_code == 404

    delete_missing_folder = await client.delete("/api/todo/folders/9999", headers=headers)
    assert delete_missing_folder.status_code == 404

    update_missing_item = await client.patch("/api/todo/items/9999", json={"done": True}, headers=headers)
    assert update_missing_item.status_code == 404

    delete_missing_item = await client.delete("/api/todo/items/9999", headers=headers)
    assert delete_missing_item.status_code == 404


async def test_reorder_items_is_atomic_and_moves_between_lists(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}

    list_a = (await client.post("/api/todo/folders", json={"name": "List A"}, headers=headers)).json()
    list_b = (await client.post("/api/todo/folders", json={"name": "List B"}, headers=headers)).json()
    made = []
    for title in ("one", "two", "three"):
        resp = await client.post("/api/todo/items", json={"folder_id": list_a["id"], "title": title}, headers=headers)
        assert resp.status_code == 201, resp.text
        made.append(resp.json())

    # Move the first task to the other list and close the gap it left behind,
    # all in a single request.
    payload = [
        {"item_id": made[0]["id"], "folder_id": list_b["id"], "position": 0},
        {"item_id": made[1]["id"], "folder_id": list_a["id"], "position": 0},
        {"item_id": made[2]["id"], "folder_id": list_a["id"], "position": 1},
    ]
    resp = await client.put("/api/todo/items/reorder", json=payload, headers=headers)
    assert resp.status_code == 200, resp.text

    items = (await client.get("/api/todo/items", headers=headers)).json()
    by_id = {item["id"]: item for item in items}
    assert by_id[made[0]["id"]]["folder_id"] == list_b["id"]
    assert by_id[made[1]["id"]]["position"] == 0
    assert by_id[made[2]["id"]]["position"] == 1


async def test_reorder_items_rejects_unknown_item_without_partial_writes(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    folder = (await client.post("/api/todo/folders", json={"name": "Atomic"}, headers=headers)).json()
    first = (
        await client.post("/api/todo/items", json={"folder_id": folder["id"], "title": "keep"}, headers=headers)
    ).json()

    resp = await client.put(
        "/api/todo/items/reorder",
        json=[
            {"item_id": first["id"], "folder_id": folder["id"], "position": 7},
            {"item_id": 999_999, "folder_id": folder["id"], "position": 8},
        ],
        headers=headers,
    )
    assert resp.status_code == 404

    # The valid half of the request must not have been applied.
    items = (await client.get("/api/todo/items", headers=headers)).json()
    assert next(item for item in items if item["id"] == first["id"])["position"] == 0


async def test_reorder_items_rejects_duplicate_entries(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    folder = (await client.post("/api/todo/folders", json={"name": "Dupes"}, headers=headers)).json()
    item = (
        await client.post("/api/todo/items", json={"folder_id": folder["id"], "title": "x"}, headers=headers)
    ).json()

    resp = await client.put(
        "/api/todo/items/reorder",
        json=[
            {"item_id": item["id"], "folder_id": folder["id"], "position": 0},
            {"item_id": item["id"], "folder_id": folder["id"], "position": 1},
        ],
        headers=headers,
    )
    assert resp.status_code == 400


async def test_my_day_reorder_does_not_disturb_list_order(client: AsyncClient, admin_token: str):
    """The whole point of a separate `my_day_position`: ranking your day
    must not reshuffle the lists those tasks came from."""
    headers = {"Authorization": f"Bearer {admin_token}"}

    list_a = (await client.post("/api/todo/folders", json={"name": "MD A"}, headers=headers)).json()
    list_b = (await client.post("/api/todo/folders", json={"name": "MD B"}, headers=headers)).json()

    a1 = (
        await client.post(
            "/api/todo/items",
            json={"folder_id": list_a["id"], "title": "a1", "deadline": "2026-01-01"},
            headers=headers,
        )
    ).json()
    a2 = (
        await client.post(
            "/api/todo/items",
            json={"folder_id": list_a["id"], "title": "a2", "deadline": "2026-01-01"},
            headers=headers,
        )
    ).json()
    b1 = (
        await client.post(
            "/api/todo/items",
            json={"folder_id": list_b["id"], "title": "b1", "deadline": "2026-01-01"},
            headers=headers,
        )
    ).json()

    # Establish an explicit in-list order for list A, then rank the day so
    # that a2 comes first - the reverse of its list order.
    await client.put(
        "/api/todo/items/reorder",
        json=[
            {"item_id": a1["id"], "folder_id": list_a["id"], "position": 0},
            {"item_id": a2["id"], "folder_id": list_a["id"], "position": 1},
        ],
        headers=headers,
    )

    resp = await client.put(
        "/api/todo/items/my-day/reorder",
        json=[
            {"item_id": a2["id"], "my_day_position": 0},
            {"item_id": b1["id"], "my_day_position": 1},
            {"item_id": a1["id"], "my_day_position": 2},
        ],
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert [row["id"] for row in resp.json()] == [a2["id"], b1["id"], a1["id"]]

    by_id = {item["id"]: item for item in (await client.get("/api/todo/items", headers=headers)).json()}
    # Day ranking applied...
    assert by_id[a2["id"]]["my_day_position"] == 0
    assert by_id[a1["id"]]["my_day_position"] == 2
    # ...while the per-list order and ownership are untouched.
    assert by_id[a1["id"]]["position"] == 0
    assert by_id[a2["id"]]["position"] == 1
    assert by_id[a1["id"]]["folder_id"] == list_a["id"]
    assert by_id[b1["id"]]["folder_id"] == list_b["id"]


async def test_my_day_reorder_rejects_unknown_item_without_partial_writes(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    folder = (await client.post("/api/todo/folders", json={"name": "MD atomic"}, headers=headers)).json()
    item = (
        await client.post("/api/todo/items", json={"folder_id": folder["id"], "title": "keep"}, headers=headers)
    ).json()

    resp = await client.put(
        "/api/todo/items/my-day/reorder",
        json=[
            {"item_id": item["id"], "my_day_position": 5},
            {"item_id": 999_999, "my_day_position": 6},
        ],
        headers=headers,
    )
    assert resp.status_code == 404

    items = (await client.get("/api/todo/items", headers=headers)).json()
    assert next(row for row in items if row["id"] == item["id"])["my_day_position"] == 0


async def test_my_day_reorder_rejects_duplicate_entries(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    folder = (await client.post("/api/todo/folders", json={"name": "MD dupes"}, headers=headers)).json()
    item = (
        await client.post("/api/todo/items", json={"folder_id": folder["id"], "title": "x"}, headers=headers)
    ).json()

    resp = await client.put(
        "/api/todo/items/my-day/reorder",
        json=[
            {"item_id": item["id"], "my_day_position": 0},
            {"item_id": item["id"], "my_day_position": 1},
        ],
        headers=headers,
    )
    assert resp.status_code == 400


async def test_system_folder_flag_round_trips(client: AsyncClient, admin_token: str):
    """The Tasks-tab inbox is created with is_system so the UI can hide it."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    created = await client.post(
        "/api/todo/folders", json={"name": "Tasks inbox", "state": "active", "is_system": True}, headers=headers
    )
    assert created.status_code == 201
    assert created.json()["is_system"] is True

    listed = await client.get("/api/todo/folders", headers=headers)
    match = next(f for f in listed.json() if f["id"] == created.json()["id"])
    assert match["is_system"] is True


async def test_folders_default_to_non_system(client: AsyncClient, admin_token: str):
    """An ordinary list must never be flagged as system, or it would vanish
    from the sidebar."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    created = await client.post("/api/todo/folders", json={"name": "Real list"}, headers=headers)
    assert created.status_code == 201
    assert created.json()["is_system"] is False


async def test_new_item_lands_at_the_end_of_my_day(client: AsyncClient, admin_token: str):
    """New tasks must append to My Day, not wedge into the middle of it.

    my_day_position used to stay on its column default of 0, so a new task
    tied with whatever already sat at 0 and the id tiebreak dropped it into
    an arbitrary spot in a hand-dragged list.
    """
    headers = {"Authorization": f"Bearer {admin_token}"}
    folder = (await client.post("/api/todo/folders", json={"name": "Ordering"}, headers=headers)).json()

    async def add(title: str) -> dict:
        resp = await client.post(
            "/api/todo/items", json={"folder_id": folder["id"], "title": title}, headers=headers
        )
        assert resp.status_code == 201
        return resp.json()

    first = await add("first")
    second = await add("second")
    third = await add("third")

    positions = [first["my_day_position"], second["my_day_position"], third["my_day_position"]]
    assert positions == sorted(positions), positions
    assert len(set(positions)) == 3, "every new task needs its own slot"
    assert third["my_day_position"] > second["my_day_position"] > first["my_day_position"]


async def test_new_item_appends_after_a_manual_my_day_reorder(client: AsyncClient, admin_token: str):
    """The real-world case: drag My Day into shape, then add a task."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    folder = (await client.post("/api/todo/folders", json={"name": "Dragged"}, headers=headers)).json()

    made = []
    for title in ("a", "b", "c"):
        made.append(
            (
                await client.post(
                    "/api/todo/items", json={"folder_id": folder["id"], "title": title}, headers=headers
                )
            ).json()
        )

    # Drag them into a deliberate order, which packs positions into 0..2.
    reordered = list(reversed(made))
    resp = await client.put(
        "/api/todo/items/my-day/reorder",
        json=[{"item_id": item["id"], "my_day_position": i} for i, item in enumerate(reordered)],
        headers=headers,
    )
    assert resp.status_code == 200

    fresh = (
        await client.post("/api/todo/items", json={"folder_id": folder["id"], "title": "newest"}, headers=headers)
    ).json()
    assert fresh["my_day_position"] > 2, "a new task must sort below every dragged one"
