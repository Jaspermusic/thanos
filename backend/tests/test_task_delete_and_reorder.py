"""Tests for task deletion position-resequencing.

Covers the bug where delete_task omitted the required team_id arg to
_list_day_tasks → TypeError at runtime, crashing every task deletion.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient


@pytest.fixture
async def _tasks(client: AsyncClient, admin_token: str, team_id: int):
    """Create three tasks on the same day, return their data dicts."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    tasks = []
    for title in ("Alpha", "Beta", "Gamma"):
        resp = await client.post(
            "/api/tasks",
            json={
                "team_id": team_id,
                "app_name": "test-app",
                "release_name": "R1",
                "title": title,
                "due_date": "2026-09-01",
            },
            headers=headers,
        )
        assert resp.status_code == 201, resp.text
        tasks.append(resp.json())
    return tasks


async def test_delete_task_resequences_positions(
    client: AsyncClient, admin_token: str, team_id: int, _tasks: list[dict]
):
    """Deleting a task must resequence surviving siblings on the same day.
    Before the fix this raised TypeError (missing positional arg team_id).
    """
    headers = {"Authorization": f"Bearer {admin_token}"}

    # Delete the middle task
    resp = await client.delete(f"/api/tasks/{_tasks[1]['id']}", headers=headers)
    assert resp.status_code == 204, resp.text

    # Remaining tasks should have contiguous positions starting at 0
    listed = await client.get("/api/tasks", headers=headers)
    assert listed.status_code == 200
    day_tasks = [t for t in listed.json() if t["due_date"] == "2026-09-01"]
    positions = [t["position"] for t in sorted(day_tasks, key=lambda t: t["position"])]
    assert positions == [0, 1], f"Expected [0, 1] but got {positions}"
