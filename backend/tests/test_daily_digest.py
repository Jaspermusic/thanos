"""Regression coverage for the daily digest background job.

This job runs on APScheduler with no HTTP response to carry an error, so a
failure only ever surfaces as a traceback in the app log. It shipped broken
for exactly that reason: it selected RecurringTask without eager-loading
`rules`/`overrides`, and the lazy load inside generate_occurrences raised
MissingGreenlet on every run. These tests call the job the same way the
scheduler does - through a real async session - which is the only way that
class of bug is visible.
"""

from datetime import date, timedelta

from httpx import AsyncClient

from app.services.scheduler import compute_daily_digest


async def test_daily_digest_runs_with_no_data(client: AsyncClient):
    del client  # fixture swaps in the test database
    summary = await compute_daily_digest()
    assert summary["overdue_count"] == 0
    assert summary["due_today_count"] == 0


async def test_daily_digest_counts_tasks_and_recurring_occurrences(client: AsyncClient, admin_token: str, team_id: int):
    headers = {"Authorization": f"Bearer {admin_token}"}
    today = date.today()

    for offset, title in ((-3, "overdue one"), (-1, "overdue two"), (0, "due today")):
        resp = await client.post(
            "/api/tasks",
            json={
                "team_id": team_id,
                "app_name": "ATSEv2",
                "release_name": "R1",
                "title": title,
                "due_date": (today + timedelta(days=offset)).isoformat(),
            },
            headers=headers,
        )
        assert resp.status_code == 201, resp.text

    # A train whose cadence lands exactly on today, so the digest has to walk
    # the recurrence rules to find it.
    resp = await client.post(
        "/api/recurring",
        json={
            "team_id": team_id,
            "key": "digest-train",
            "app_name": "ATSEv2",
            "title_template": "ATSEv2 R{n}",
            "start_number": 14,
            "first_rule": {
                "effective_from": (today - timedelta(weeks=4)).isoformat(),
                "interval_weeks": 2,
            },
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text

    summary = await compute_daily_digest()

    assert summary["date"] == today.isoformat()
    assert summary["overdue_count"] == 2
    # one one-off task due today + the recurring occurrence landing on today
    assert summary["due_today_count"] == 2


async def test_daily_digest_ignores_completed_tasks(client: AsyncClient, admin_token: str, team_id: int):
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.post(
        "/api/tasks",
        json={
            "team_id": team_id,
            "app_name": "ATSEv2",
            "release_name": "R1",
            "title": "already finished",
            "due_date": (date.today() - timedelta(days=5)).isoformat(),
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    task_id = resp.json()["id"]

    # status is not settable at creation time, so close it out afterwards
    done = await client.patch(f"/api/tasks/{task_id}", json={"status": "done"}, headers=headers)
    assert done.status_code == 200, done.text

    summary = await compute_daily_digest()
    assert summary["overdue_count"] == 0


async def test_daily_digest_ignores_skipped_occurrences(client: AsyncClient, admin_token: str, team_id: int):
    """A skipped occurrence is still *generated* (so the calendar can strike
    it through) but is explicitly not work due today. Before the engine
    started emitting skipped occurrences this was free; now the digest has
    to filter them itself, and getting that wrong would report a release as
    due on a day it was deliberately cancelled."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    today = date.today()
    # Cadence chosen so a slot lands exactly on today.
    resp = await client.post(
        "/api/recurring",
        json={
            "team_id": team_id,
            "key": "skip-digest-train",
            "app_name": "ATSEv2",
            "title_template": "ATSEv2 R{n}",
            "start_number": 20,
            "first_rule": {"effective_from": (today - timedelta(weeks=4)).isoformat(), "interval_weeks": 2},
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text

    assert (await compute_daily_digest())["due_today_count"] == 1

    skip = await client.post(
        "/api/recurring/skip-digest-train/overrides",
        json={"occurrence_date": today.isoformat(), "skipped": True},
        headers=headers,
    )
    assert skip.status_code == 200, skip.text

    assert (await compute_daily_digest())["due_today_count"] == 0

    # ...and un-skipping brings it back, which is the whole point of the
    # occurrence surviving the skip.
    unskip = await client.post(
        "/api/recurring/skip-digest-train/overrides",
        json={"occurrence_date": today.isoformat(), "skipped": False},
        headers=headers,
    )
    assert unskip.status_code == 200, unskip.text
    assert (await compute_daily_digest())["due_today_count"] == 1
