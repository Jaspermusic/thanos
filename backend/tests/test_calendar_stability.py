"""Calendar-stability regression tests.

The calendar is the flagship feature of Thanos, and its core interaction
(drag a task to a new date, or edit it via the modal) is a PATCH against
`/api/tasks/{id}` with a `due_date` change. These tests pin down the exact
bug class that once caused that PATCH to 500 even though the underlying
task mutation had already committed (a `datetime.date` value inside the
audit log's `detail` JSON payload broke SQLite's JSON encoder) - and more
generally assert that audit-log failures can never surface as a failed
request, since the audit trail is best-effort bookkeeping, not the
mutation itself.
"""

from __future__ import annotations

from datetime import date

from httpx import AsyncClient

from app.services.audit import _json_safe


def test_json_safe_coerces_date_values():
    """Regression test for the core drag/edit 500 bug: a bare `date` object
    in an audit detail dict must not raise when written to a JSON column."""
    safe = _json_safe({"due_date": date(2026, 7, 15), "notes": "done"})
    assert safe == {"due_date": "2026-07-15", "notes": "done"}


def test_json_safe_handles_empty_and_none():
    assert _json_safe(None) == {}
    assert _json_safe({}) == {}


async def test_reschedule_task_via_patch_succeeds(client: AsyncClient, admin_token: str, team_id: int):
    """This is the exact calendar drag-and-drop interaction: a PATCH that
    changes only `due_date`. Must not 500, and the audit log write (which
    embeds the date in its `detail` payload) must not affect the response."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    created = (
        await client.post(
            "/api/tasks",
            json={
                "team_id": team_id,
                "app_name": "payments-service",
                "release_name": "R25.4",
                "title": "Reschedule me",
                "due_date": "2026-08-01",
            },
            headers=headers,
        )
    ).json()

    resp = await client.patch(f"/api/tasks/{created['id']}", json={"due_date": "2026-08-15"}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["due_date"] == "2026-08-15"

    # The task must have actually moved, not just silently failed to update.
    listed = await client.get("/api/tasks", headers=headers)
    moved = next(t for t in listed.json() if t["id"] == created["id"])
    assert moved["due_date"] == "2026-08-15"


async def test_reschedule_and_cr_number_change_together(client: AsyncClient, admin_token: str, team_id: int):
    """Editing via the calendar's detail modal changes due_date + cr_number
    in one PATCH - must all persist together in a single commit."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    created = (
        await client.post(
            "/api/tasks",
            json={
                "team_id": team_id,
                "app_name": "checkout",
                "release_name": "R2",
                "title": "Combined edit",
                "due_date": "2026-09-01",
            },
            headers=headers,
        )
    ).json()

    resp = await client.patch(
        f"/api/tasks/{created['id']}",
        json={"due_date": "2026-09-10", "cr_number": "CHG12345"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["due_date"] == "2026-09-10"
    assert body["cr_number"] == "CHG12345"


async def test_repeated_reschedules_are_stable(client: AsyncClient, admin_token: str, team_id: int):
    """Dragging a task across several days in a row (a realistic calendar
    session) must remain consistent - no drift, no duplicate audit-induced
    failures across repeated mutations of the same row."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    created = (
        await client.post(
            "/api/tasks",
            json={
                "team_id": team_id,
                "app_name": "drag-app",
                "release_name": "R1",
                "title": "Drag repeatedly",
                "due_date": "2026-07-01",
            },
            headers=headers,
        )
    ).json()

    for d in ["2026-07-02", "2026-07-03", "2026-07-10", "2026-06-30", "2026-07-15"]:
        resp = await client.patch(f"/api/tasks/{created['id']}", json={"due_date": d}, headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["due_date"] == d

    final = await client.get("/api/tasks", headers=headers)
    task = next(t for t in final.json() if t["id"] == created["id"])
    assert task["due_date"] == "2026-07-15"


async def test_calendar_reflects_rescheduled_task(client: AsyncClient, admin_token: str, team_id: int):
    """The calendar feed (/api/calendar) must show the task on its *new*
    date and not its original date after a reschedule."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    created = (
        await client.post(
            "/api/tasks",
            json={
                "team_id": team_id,
                "app_name": "calendar-app",
                "release_name": "R1",
                "title": "Calendar sync check",
                "due_date": "2026-07-01",
            },
            headers=headers,
        )
    ).json()
    await client.patch(f"/api/tasks/{created['id']}", json={"due_date": "2026-07-20"}, headers=headers)

    old_window = await client.get(
        "/api/calendar", params={"start": "2026-06-28T00:00:00", "end": "2026-07-03T00:00:00"}, headers=headers
    )
    assert all(e["title"] != "Calendar sync check" for e in old_window.json())

    new_window = await client.get(
        "/api/calendar", params={"start": "2026-07-18T00:00:00", "end": "2026-07-22T00:00:00"}, headers=headers
    )
    assert any(e["title"] == "Calendar sync check" and e["date"] == "2026-07-20" for e in new_window.json())
