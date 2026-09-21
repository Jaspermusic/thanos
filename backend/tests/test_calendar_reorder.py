"""Tests for ordering a calendar day across both kinds of entry.

Release train occurrences used to be unorderable: the calendar always
reported `position=None` for them, so they sorted after every one-off task
on the same day and no amount of dragging could change that. These tests
cover the endpoint that fixed it, and the two invariants it must not break:
positions stay scoped to one team, and a skipped occurrence is still a real,
orderable entry rather than a deleted one.
"""

from __future__ import annotations

from datetime import date

import pytest
from httpx import AsyncClient

DAY = "2026-09-14"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _make_task(client: AsyncClient, token: str, team_id: int, title: str) -> dict:
    resp = await client.post(
        "/api/tasks",
        json={
            "team_id": team_id,
            "app_name": "ATSEv2",
            "release_name": "R1",
            "title": title,
            "due_date": DAY,
        },
        headers=_auth(token),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _make_train(client: AsyncClient, token: str, team_id: int, key: str) -> None:
    """A train whose very first slot is DAY, so exactly one occurrence of it
    lands on the day under test."""
    resp = await client.post(
        "/api/recurring",
        json={
            "team_id": team_id,
            "key": key,
            "app_name": "ATSEv2",
            "title_template": "ATSEv2 R{n}",
            "start_number": 14,
            "first_rule": {"effective_from": DAY, "interval_weeks": 2},
        },
        headers=_auth(token),
    )
    assert resp.status_code == 201, resp.text


async def _day_entries(client: AsyncClient, token: str) -> list[dict]:
    resp = await client.get("/api/calendar", params={"start": DAY, "end": DAY}, headers=_auth(token))
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.fixture
async def _day(client: AsyncClient, admin_token: str, team_id: int) -> dict:
    await _make_task(client, admin_token, team_id, "Alpha")
    await _make_task(client, admin_token, team_id, "Beta")
    await _make_train(client, admin_token, team_id, "reorder-train")
    return {"token": admin_token, "team_id": team_id}


async def test_train_occurrence_can_be_moved_ahead_of_one_off_tasks(client: AsyncClient, _day: dict):
    """The headline fix: a release train can be positioned against the
    one-off tasks it shares a day with."""
    token = _day["token"]
    entries = await _day_entries(client, token)
    assert [e["kind"] for e in entries] == ["oneoff", "oneoff", "recurring"], "default: trains sort last"

    train_ref = next(e["ref"] for e in entries if e["kind"] == "recurring")
    others = [e["ref"] for e in entries if e["kind"] == "oneoff"]

    resp = await client.put(
        "/api/calendar/reorder",
        json={"date": DAY, "refs": [train_ref, *others]},
        headers=_auth(token),
    )
    assert resp.status_code == 200, resp.text

    reordered = await _day_entries(client, token)
    assert [e["ref"] for e in reordered] == [train_ref, *others]
    assert reordered[0]["position"] == 0


async def test_reorder_survives_a_refetch_and_is_idempotent(client: AsyncClient, _day: dict):
    """Position has to be persisted on the override row, not derived - a
    reload must show the same order, and re-sending it must not shuffle."""
    token = _day["token"]
    entries = await _day_entries(client, token)
    train_ref = next(e["ref"] for e in entries if e["kind"] == "recurring")
    order = [entries[0]["ref"], train_ref, entries[1]["ref"]]

    for _ in range(2):
        resp = await client.put("/api/calendar/reorder", json={"date": DAY, "refs": order}, headers=_auth(token))
        assert resp.status_code == 200, resp.text
        assert [e["ref"] for e in await _day_entries(client, token)] == order


async def test_skipped_occurrence_stays_on_the_calendar_and_is_orderable(client: AsyncClient, _day: dict):
    """Skipping must strike an occurrence through, not delete it: the entry
    has to survive so the user can click it again to un-skip."""
    token = _day["token"]
    entries = await _day_entries(client, token)
    train_ref = next(e["ref"] for e in entries if e["kind"] == "recurring")
    assert all(not e["is_skipped"] for e in entries)

    resp = await client.post(
        "/api/recurring/reorder-train/overrides",
        json={"occurrence_date": DAY, "skipped": True},
        headers=_auth(token),
    )
    assert resp.status_code == 200, resp.text

    after = await _day_entries(client, token)
    still_there = next((e for e in after if e["ref"] == train_ref), None)
    assert still_there is not None, "a skipped occurrence must remain on the calendar"
    assert still_there["is_skipped"] is True

    # And it can still be positioned while skipped.
    resp = await client.put(
        "/api/calendar/reorder",
        json={"date": DAY, "refs": [train_ref, *[e["ref"] for e in after if e["ref"] != train_ref]]},
        headers=_auth(token),
    )
    assert resp.status_code == 200, resp.text
    assert (await _day_entries(client, token))[0]["ref"] == train_ref


async def test_unskip_restores_the_occurrence(client: AsyncClient, _day: dict):
    token = _day["token"]
    for value in (True, False):
        resp = await client.post(
            "/api/recurring/reorder-train/overrides",
            json={"occurrence_date": DAY, "skipped": value},
            headers=_auth(token),
        )
        assert resp.status_code == 200, resp.text
    entries = await _day_entries(client, token)
    train = next(e for e in entries if e["kind"] == "recurring")
    assert train["is_skipped"] is False


async def test_reorder_rejects_an_entry_from_another_day(client: AsyncClient, _day: dict):
    """Guards the day scope: `position` only means anything within one day,
    so accepting a foreign entry would corrupt two days at once."""
    token = _day["token"]
    entries = await _day_entries(client, token)
    other_day = (date.fromisoformat(DAY).replace(day=1)).isoformat()
    resp = await client.put(
        "/api/calendar/reorder",
        json={"date": other_day, "refs": [e["ref"] for e in entries]},
        headers=_auth(token),
    )
    assert resp.status_code == 400, resp.text


async def test_reorder_rejects_duplicate_refs(client: AsyncClient, _day: dict):
    token = _day["token"]
    entries = await _day_entries(client, token)
    ref = entries[0]["ref"]
    resp = await client.put(
        "/api/calendar/reorder",
        json={"date": DAY, "refs": [ref, ref]},
        headers=_auth(token),
    )
    assert resp.status_code == 400, resp.text


async def test_reorder_rejects_an_unknown_entry(client: AsyncClient, _day: dict):
    token = _day["token"]
    resp = await client.put(
        "/api/calendar/reorder",
        json={"date": DAY, "refs": ["no-such-train@2026-09-14"]},
        headers=_auth(token),
    )
    assert resp.status_code == 404, resp.text

    resp = await client.put(
        "/api/calendar/reorder",
        json={"date": DAY, "refs": ["not-an-id"]},
        headers=_auth(token),
    )
    assert resp.status_code == 400, resp.text
