from __future__ import annotations

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.asyncio


async def test_environment_tags_crud_reorder_and_delete_guard(client: AsyncClient, admin_token: str, team_id: int):
    headers = {"Authorization": f"Bearer {admin_token}"}

    seeded = await client.get("/api/environment-tags", headers=headers)
    assert seeded.status_code == 200, seeded.text
    assert [tag["name"] for tag in seeded.json()[:5]] == ["dev", "cert", "prod", "extra", "scripts"]

    created = await client.post(
        "/api/environment-tags",
        json={"name": "perf", "color": "#3366aa"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    perf = created.json()
    assert perf["position"] == 5

    moved = await client.put(
        "/api/environment-tags/reorder",
        json=[
            {"id": perf["id"], "position": 0},
            {"id": 1, "position": 1},
        ],
        headers=headers,
    )
    assert moved.status_code == 200, moved.text
    tags = await client.get("/api/environment-tags", headers=headers)
    assert tags.json()[0]["name"] == "perf"

    task_resp = await client.post(
        "/api/tasks",
        json={
            "team_id": team_id,
            "app_name": "payments-service",
            "release_name": "R42",
            "title": "Perf validation",
            "due_date": "2026-08-01",
            "environment": "perf",
        },
        headers=headers,
    )
    assert task_resp.status_code == 201, task_resp.text

    recurring_resp = await client.post(
        "/api/recurring",
        json={
            "team_id": team_id,
            "title_template": "Perf Train {n}",
            "environment": "perf",
            "first_rule": {"effective_from": "2026-08-01", "interval_weeks": 2},
        },
        headers=headers,
    )
    assert recurring_resp.status_code == 201, recurring_resp.text
    recurring_key = recurring_resp.json()["key"]

    renamed = await client.patch(
        f"/api/environment-tags/{perf['id']}",
        json={"name": "perf-blue", "color": "#224488"},
        headers=headers,
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "perf-blue"
    assert renamed.json()["color"] == "#224488"

    tasks = await client.get("/api/tasks", headers=headers)
    assert tasks.status_code == 200
    assert any(task["environment"] == "perf-blue" for task in tasks.json())

    trains = await client.get("/api/recurring", headers=headers)
    assert trains.status_code == 200
    train = next(item for item in trains.json() if item["key"] == recurring_key)
    assert train["environment"] == "perf-blue"

    blocked_delete = await client.delete(f"/api/environment-tags/{perf['id']}", headers=headers)
    assert blocked_delete.status_code == 400
    assert "still used" in blocked_delete.json()["detail"]

    free = await client.post(
        "/api/environment-tags",
        json={"name": "cleanup-only", "color": "#445566"},
        headers=headers,
    )
    assert free.status_code == 201, free.text
    free_id = free.json()["id"]
    deleted = await client.delete(f"/api/environment-tags/{free_id}", headers=headers)
    assert deleted.status_code == 204
