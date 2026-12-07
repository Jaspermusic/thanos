"""Integration tests exercising the real FastAPI app end-to-end (auth, RBAC,
tasks CRUD, recurring cadence changes, and the script registry) against an
isolated on-disk sqlite database per test."""

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.asyncio


async def test_login_success(client: AsyncClient):
    resp = await client.post("/api/auth/login", data={"username": "admin", "password": "changeme123"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["role"] == "admin"
    assert body["access_token"]


async def test_login_wrong_password_rejected(client: AsyncClient):
    resp = await client.post("/api/auth/login", data={"username": "admin", "password": "wrong"})
    assert resp.status_code == 401


async def test_login_locks_out_after_repeated_failures(client: AsyncClient):
    from app.security import LOGIN_MAX_ATTEMPTS

    for _ in range(LOGIN_MAX_ATTEMPTS):
        resp = await client.post("/api/auth/login", data={"username": "admin", "password": "wrong"})
        assert resp.status_code == 401
    locked_resp = await client.post("/api/auth/login", data={"username": "admin", "password": "wrong"})
    assert locked_resp.status_code == 429
    # Even the CORRECT password is rejected while locked out - the whole
    # point is limiting guesses per unit time, not just wrong guesses.
    still_locked = await client.post("/api/auth/login", data={"username": "admin", "password": "changeme123"})
    assert still_locked.status_code == 429


async def test_security_headers_present(client: AsyncClient):
    resp = await client.get("/health")
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"


async def test_create_user_rejects_short_password(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.post(
        "/api/auth/users", json={"username": "shortpw", "password": "short", "role": "viewer"}, headers=headers
    )
    # Length is enforced by the schema now, so this is a 422 - but the body
    # must still say something a human can act on, not quote a regex.
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert isinstance(detail, str)
    assert "Password" in detail and "8" in detail


async def test_create_user_rejects_bad_username_readably(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.post(
        "/api/auth/users", json={"username": "has space", "password": "longenough1"}, headers=headers
    )
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert "Username" in detail
    assert "^" not in detail  # no raw regex leaking into the UI


async def test_health_and_metrics_public(client: AsyncClient):
    assert (await client.get("/health")).status_code == 200
    assert (await client.get("/metrics")).status_code == 200


async def test_tasks_require_auth(client: AsyncClient):
    resp = await client.get("/api/tasks")
    assert resp.status_code == 401


async def test_create_and_list_task(client: AsyncClient, admin_token: str, team_id: int):
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.post(
        "/api/tasks",
        json={
            "team_id": team_id,
            "app_name": "payments-service",
            "release_name": "R25.4",
            "title": "Create CR",
            "due_date": "2026-08-01",
            "environment": "prod",
            "owner": "justin",
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    task = resp.json()
    assert task["app_name"] == "payments-service"

    listed = await client.get("/api/tasks", headers=headers)
    assert listed.status_code == 200
    assert any(t["id"] == task["id"] for t in listed.json())


async def test_update_task_fields(client: AsyncClient, admin_token: str, team_id: int):
    headers = {"Authorization": f"Bearer {admin_token}"}
    created = (
        await client.post(
            "/api/tasks",
            json={"team_id": team_id, "app_name": "booking-api", "release_name": "R1", "title": "Deploy"},
            headers=headers,
        )
    ).json()

    resp = await client.patch(f"/api/tasks/{created['id']}", json={"title": "Deploy v2"}, headers=headers)
    assert resp.status_code == 200
    assert resp.json()["title"] == "Deploy v2"


async def test_viewer_cannot_create_task(client: AsyncClient, admin_token: str, team_id: int):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    await client.post(
        "/api/auth/users", json={"username": "viewer1", "password": "pw123456", "role": "viewer"}, headers=admin_headers
    )

    login = await client.post("/api/auth/login", data={"username": "viewer1", "password": "pw123456"})
    viewer_token = login.json()["access_token"]
    viewer_headers = {"Authorization": f"Bearer {viewer_token}"}

    resp = await client.post(
        "/api/tasks",
        json={"team_id": team_id, "app_name": "x", "release_name": "y", "title": "z"},
        headers=viewer_headers,
    )
    assert resp.status_code == 403


async def test_recurring_create_and_change_cadence(client: AsyncClient, admin_token: str, team_id: int):
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.post(
        "/api/recurring",
        json={
            "team_id": team_id,
            "key": "test-train",
            "app_name": "ATSEv2",
            "title_template": "ATSEv2 R{n}",
            "start_number": 14,
            "first_rule": {"effective_from": "2026-07-06", "interval_weeks": 2},
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text

    occs = await client.get("/api/recurring/test-train/occurrences?start=2026-07-01&end=2026-08-31", headers=headers)
    titles = [o["title"] for o in occs.json()]
    assert "ATSEv2 R14" in titles and "ATSEv2 R15" in titles

    rule_resp = await client.post(
        "/api/recurring/test-train/rules",
        json={"effective_from": "2026-10-05", "interval_weeks": 3},
        headers=headers,
    )
    assert rule_resp.status_code == 200
    assert len(rule_resp.json()["rules"]) == 2


async def test_recurring_override_skip(client: AsyncClient, admin_token: str, team_id: int):
    headers = {"Authorization": f"Bearer {admin_token}"}
    await client.post(
        "/api/recurring",
        json={
            "team_id": team_id,
            "key": "skip-train",
            "app_name": "X",
            "first_rule": {"effective_from": "2026-01-01", "interval_weeks": 1},
        },
        headers=headers,
    )
    await client.post(
        "/api/recurring/skip-train/overrides",
        json={"occurrence_date": "2026-01-08", "skipped": True},
        headers=headers,
    )
    occs = await client.get("/api/recurring/skip-train/occurrences?start=2026-01-01&end=2026-01-22", headers=headers)
    body = occs.json()
    by_date = {o["occurrence_date"]: o for o in body}

    # Skipping marks an occurrence, it does not delete it. Dropping it would
    # make "skip" indistinguishable from a delete and leave nothing to click
    # to undo it - the entry has to stay so it can be struck through and
    # un-skipped.
    assert "2026-01-08" in by_date
    assert by_date["2026-01-08"]["skipped"] is True
    assert all(not by_date[d]["skipped"] for d in by_date if d != "2026-01-08")

    # Release numbering counts the slot regardless: a cancelled R15 does not
    # renumber R16 into its place.
    numbers = [o["number"] for o in sorted(body, key=lambda o: o["occurrence_date"])]
    assert numbers == sorted(numbers)
    assert len(set(numbers)) == len(numbers)


async def test_recurring_override_reschedule_moves_calendar_entry(client: AsyncClient, admin_token: str, team_id: int):
    headers = {"Authorization": f"Bearer {admin_token}"}
    await client.post(
        "/api/recurring",
        json={
            "team_id": team_id,
            "key": "reschedule-train",
            "app_name": "X",
            "first_rule": {"effective_from": "2026-02-01", "interval_weeks": 1},
        },
        headers=headers,
    )
    resp = await client.post(
        "/api/recurring/reschedule-train/overrides",
        json={"occurrence_date": "2026-02-08", "override_date": "2026-02-10"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text

    occs = await client.get(
        "/api/recurring/reschedule-train/occurrences?start=2026-02-01&end=2026-02-28", headers=headers
    )
    occ = next(item for item in occs.json() if item["slot_date"] == "2026-02-08")
    assert occ["occurrence_date"] == "2026-02-10"
    assert occ["rescheduled"] is True

    calendar = await client.get("/api/calendar?start=2026-02-01&end=2026-02-28", headers=headers)
    entry = next(item for item in calendar.json() if item["ref"] == "reschedule-train@2026-02-08")
    assert entry["date"] == "2026-02-10"
    assert entry["rescheduled"] is True


async def test_recurring_override_partial_update_does_not_clobber_other_fields(
    client: AsyncClient, admin_token: str, team_id: int
):
    """Regression test: saving just `notes` used to silently blank out a
    previously-set `title`/`cr_number` because the old endpoint replaced
    the whole override row every time. It must now only touch the field
    actually sent."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    await client.post(
        "/api/recurring",
        json={
            "team_id": team_id,
            "key": "partial-train",
            "app_name": "X",
            "first_rule": {"effective_from": "2026-03-01", "interval_weeks": 1},
        },
        headers=headers,
    )
    await client.post(
        "/api/recurring/partial-train/overrides",
        json={"occurrence_date": "2026-03-08", "title": "Custom title", "cr_number": "CR-1"},
        headers=headers,
    )
    # a later save that only touches notes must not wipe title/cr_number
    resp = await client.post(
        "/api/recurring/partial-train/overrides",
        json={"occurrence_date": "2026-03-08", "notes": "just a note"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text

    occs = await client.get("/api/recurring/partial-train/occurrences?start=2026-03-01&end=2026-03-31", headers=headers)
    occ = next(item for item in occs.json() if item["slot_date"] == "2026-03-08")
    assert occ["title"] == "Custom title"
    assert occ["cr_number"] == "CR-1"
    assert occ["notes"] == "just a note"


async def test_recurring_clear_override_reverts_occurrence(client: AsyncClient, admin_token: str, team_id: int):
    headers = {"Authorization": f"Bearer {admin_token}"}
    await client.post(
        "/api/recurring",
        json={
            "team_id": team_id,
            "key": "clear-train",
            "title_template": "R{n}",
            "start_number": 1,
            "first_rule": {"effective_from": "2026-04-01", "interval_weeks": 1},
        },
        headers=headers,
    )
    await client.post(
        "/api/recurring/clear-train/overrides",
        json={"occurrence_date": "2026-04-08", "title": "Custom", "override_date": "2026-04-09"},
        headers=headers,
    )
    resp = await client.delete("/api/recurring/clear-train/overrides/2026-04-08", headers=headers)
    assert resp.status_code == 200, resp.text

    occs = await client.get("/api/recurring/clear-train/occurrences?start=2026-04-01&end=2026-04-30", headers=headers)
    occ = next(item for item in occs.json() if item["slot_date"] == "2026-04-08")
    assert occ["occurrence_date"] == "2026-04-08"
    assert occ["title"] == "R2"
    assert occ["rescheduled"] is False


async def test_recurring_update_train_definition_midflight(client: AsyncClient, admin_token: str, team_id: int):
    headers = {"Authorization": f"Bearer {admin_token}"}
    await client.post(
        "/api/recurring",
        json={
            "team_id": team_id,
            "key": "edit-train",
            "title_template": "Old R{n}",
            "environment": "dev",
            "start_number": 1,
            "first_rule": {"effective_from": "2026-05-01", "interval_weeks": 2},
        },
        headers=headers,
    )
    resp = await client.patch(
        "/api/recurring/edit-train",
        json={"title_template": "New R{n}", "environment": "prod", "owner": "sre-team"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["title_template"] == "New R{n}"
    assert body["environment"] == "prod"
    assert body["owner"] == "sre-team"
    assert body["start_number"] == 1  # untouched fields stay as-is

    occs = await client.get("/api/recurring/edit-train/occurrences?start=2026-05-01&end=2026-05-02", headers=headers)
    assert occs.json()[0]["title"] == "New R1"


async def test_recurring_delete_rule_requires_at_least_one_remaining(
    client: AsyncClient, admin_token: str, team_id: int
):
    headers = {"Authorization": f"Bearer {admin_token}"}
    create = await client.post(
        "/api/recurring",
        json={
            "team_id": team_id,
            "key": "rule-train",
            "first_rule": {"effective_from": "2026-06-01", "interval_weeks": 2},
        },
        headers=headers,
    )
    only_rule_id = create.json()["rules"][0]["id"]

    # can't delete the only rule
    resp = await client.delete(f"/api/recurring/rule-train/rules/{only_rule_id}", headers=headers)
    assert resp.status_code == 400

    added = await client.post(
        "/api/recurring/rule-train/rules",
        json={"effective_from": "2026-09-01", "interval_weeks": 3},
        headers=headers,
    )
    second_rule_id = next(r["id"] for r in added.json()["rules"] if r["id"] != only_rule_id)

    resp = await client.delete(f"/api/recurring/rule-train/rules/{second_rule_id}", headers=headers)
    assert resp.status_code == 200, resp.text
    assert len(resp.json()["rules"]) == 1


async def test_task_reorder_persists_within_day(client: AsyncClient, admin_token: str, team_id: int):
    headers = {"Authorization": f"Bearer {admin_token}"}
    created = []
    for title in ("First", "Second", "Third"):
        response = await client.post(
            "/api/tasks",
            json={
                "team_id": team_id,
                "app_name": "calendar-app",
                "release_name": "R1",
                "title": title,
                "due_date": "2026-08-02",
            },
            headers=headers,
        )
        assert response.status_code == 201, response.text
        created.append(response.json())

    reordered = await client.put(
        "/api/tasks/reorder",
        json=[
            {"id": created[2]["id"], "position": 0},
            {"id": created[0]["id"], "position": 1},
            {"id": created[1]["id"], "position": 2},
        ],
        headers=headers,
    )
    assert reordered.status_code == 200, reordered.text
    assert [task["id"] for task in reordered.json()] == [created[2]["id"], created[0]["id"], created[1]["id"]]

    listed = await client.get("/api/tasks", headers=headers)
    same_day = [task for task in listed.json() if task["due_date"] == "2026-08-02"]
    assert [task["id"] for task in same_day] == [created[2]["id"], created[0]["id"], created[1]["id"]]
    assert [task["position"] for task in same_day] == [0, 1, 2]

    calendar = await client.get("/api/calendar?start=2026-08-01&end=2026-08-03", headers=headers)
    assert calendar.status_code == 200, calendar.text
    entries = [entry for entry in calendar.json() if entry["date"] == "2026-08-02"]
    assert [entry["title"] for entry in entries] == ["Third", "First", "Second"]


async def test_recurring_create_auto_slug_collision_and_occurrence_cr_override(
    client: AsyncClient, admin_token: str, team_id: int
):
    headers = {"Authorization": f"Bearer {admin_token}"}

    first = await client.post(
        "/api/recurring",
        json={
            "team_id": team_id,
            "title_template": "ATSEv2 R{n}",
            "start_number": 14,
            "first_rule": {"effective_from": "2026-07-06", "interval_weeks": 2},
        },
        headers=headers,
    )
    assert first.status_code == 201, first.text
    first_body = first.json()
    assert first_body["key"] == "atsev2-r"
    assert first_body["app_name"] == "General"
    assert first_body["owner"] == ""

    second = await client.post(
        "/api/recurring",
        json={
            "team_id": team_id,
            "title_template": "ATSEv2 R{n}",
            "start_number": 20,
            "first_rule": {"effective_from": "2026-08-03", "interval_weeks": 2},
        },
        headers=headers,
    )
    assert second.status_code == 201, second.text
    assert second.json()["key"] == "atsev2-r-2"

    override = await client.post(
        f"/api/recurring/{first_body['key']}/overrides",
        json={"occurrence_date": "2026-07-20", "notes": "CAB approved", "cr_number": "CR-4242"},
        headers=headers,
    )
    assert override.status_code == 200, override.text

    occurrences = await client.get(
        f"/api/recurring/{first_body['key']}/occurrences?start=2026-07-01&end=2026-08-31",
        headers=headers,
    )
    assert occurrences.status_code == 200, occurrences.text
    occ = next(item for item in occurrences.json() if item["occurrence_date"] == "2026-07-20")
    assert occ["cr_number"] == "CR-4242"
    assert occ["notes"] == "CAB approved"

    calendar = await client.get("/api/calendar?start=2026-07-01&end=2026-08-31", headers=headers)
    assert calendar.status_code == 200, calendar.text
    entry = next(item for item in calendar.json() if item["ref"] == f"{first_body['key']}@2026-07-20")
    assert entry["cr_number"] == "CR-4242"


async def test_runner_and_script_endpoints_are_gone(client: AsyncClient, admin_token: str):
    """The Runner (git-backed scripts) and the older Script Registry were
    removed entirely; none of their endpoints may still answer."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    for method, path in (
        ("get", "/api/git/repos"),
        ("get", "/api/git/scripts"),
        ("get", "/api/git/secrets"),
        ("get", "/api/git/credentials"),
        ("get", "/api/git/runs/1"),
        ("post", "/api/scripts"),
        ("post", "/api/scripts/run"),
        ("get", "/api/admin/runner/overview"),
    ):
        resp = await client.request(method.upper(), path, json={} if method == "post" else None, headers=headers)
        assert resp.status_code in (404, 405), f"{method} {path} -> {resp.status_code}"


async def test_audit_log_records_actions(client: AsyncClient, admin_token: str, team_id: int):
    headers = {"Authorization": f"Bearer {admin_token}"}
    await client.post(
        "/api/tasks", json={"team_id": team_id, "app_name": "a", "release_name": "b", "title": "c"}, headers=headers
    )
    audit = await client.get("/api/audit", headers=headers)
    assert audit.status_code == 200
    actions = [a["action"] for a in audit.json()]
    assert "task.create" in actions
    assert "auth.login" in actions


async def test_admin_can_reset_password_deactivate_and_delete_user(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    created = await client.post(
        "/api/auth/users", json={"username": "temp_user", "password": "orig1234"}, headers=headers
    )
    assert created.status_code == 201
    user = created.json()
    assert user["role"] == "viewer"  # role is never accepted from the client-facing create form anymore

    # Reset password, then confirm the user can log in with the new one.
    reset = await client.patch(f"/api/auth/users/{user['id']}", json={"password": "newpass99"}, headers=headers)
    assert reset.status_code == 200
    login = await client.post("/api/auth/login", data={"username": "temp_user", "password": "newpass99"})
    assert login.status_code == 200

    # Deactivate blocks further login.
    deactivate = await client.patch(f"/api/auth/users/{user['id']}", json={"is_active": False}, headers=headers)
    assert deactivate.status_code == 200
    blocked_login = await client.post("/api/auth/login", data={"username": "temp_user", "password": "newpass99"})
    assert blocked_login.status_code == 401

    # Delete removes the user entirely.
    deleted = await client.delete(f"/api/auth/users/{user['id']}", headers=headers)
    assert deleted.status_code == 204
    listed = await client.get("/api/auth/users", headers=headers)
    assert user["id"] not in [u["id"] for u in listed.json()]


async def test_admin_cannot_deactivate_or_delete_own_account(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    me = await client.get("/api/auth/me", headers=headers)
    admin_id = me.json()["id"]

    resp = await client.patch(f"/api/auth/users/{admin_id}", json={"is_active": False}, headers=headers)
    assert resp.status_code == 400

    resp = await client.delete(f"/api/auth/users/{admin_id}", headers=headers)
    assert resp.status_code == 400


async def test_self_password_change_requires_correct_current_password(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    wrong = await client.patch(
        "/api/auth/me/password", json={"current_password": "wrong", "new_password": "brandnew1"}, headers=headers
    )
    assert wrong.status_code == 400

    ok = await client.patch(
        "/api/auth/me/password", json={"current_password": "changeme123", "new_password": "brandnew1"}, headers=headers
    )
    assert ok.status_code == 200
    login = await client.post("/api/auth/login", data={"username": "admin", "password": "brandnew1"})
    assert login.status_code == 200


async def test_task_is_skipped_toggle_reflects_in_calendar(client: AsyncClient, admin_token: str, team_id: int):
    headers = {"Authorization": f"Bearer {admin_token}"}
    created = await client.post(
        "/api/tasks",
        json={"team_id": team_id, "app_name": "a", "release_name": "b", "title": "skippable", "due_date": "2026-08-01"},
        headers=headers,
    )
    task_id = created.json()["id"]
    assert created.json()["is_skipped"] is False

    updated = await client.patch(f"/api/tasks/{task_id}", json={"is_skipped": True}, headers=headers)
    assert updated.status_code == 200
    assert updated.json()["is_skipped"] is True

    calendar = await client.get("/api/calendar", params={"start": "2026-07-01", "end": "2026-08-31"}, headers=headers)
    entry = next(e for e in calendar.json() if e["ref"] == str(task_id))
    assert entry["is_skipped"] is True


async def test_audit_log_is_scoped_for_non_admin_but_full_for_admin(
    client: AsyncClient, admin_token: str, team_id: int
):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    # Two operator accounts, plus a task created by the admin (unrelated to
    # either operator) so there's definitely "someone else's" activity in
    # the log to make sure it gets filtered out. Accounts have no site role
    # to set any more - reading the audit log is unlocked by holding editor
    # access on an application, so grant each of them exactly that.
    for username in ("op_one", "op_two"):
        created = await client.post(
            "/api/auth/users",
            json={"username": username, "password": "pass1234"},
            headers=admin_headers,
        )
        assert created.status_code == 201, created.text
        # New accounts are auto-enrolled as viewers on every team, so this
        # is a promotion of the existing membership, not a fresh one.
        members = await client.get(f"/api/teams/{team_id}/members", headers=admin_headers)
        member = next(m for m in members.json() if m["user_id"] == created.json()["id"])
        granted = await client.patch(
            f"/api/teams/{team_id}/members/{member['id']}",
            json={"role": "editor"},
            headers=admin_headers,
        )
        assert granted.status_code == 200, granted.text
    await client.post(
        "/api/tasks",
        json={"team_id": team_id, "app_name": "a", "release_name": "b", "title": "admin's task"},
        headers=admin_headers,
    )

    op_one_login = await client.post("/api/auth/login", data={"username": "op_one", "password": "pass1234"})
    op_one_headers = {"Authorization": f"Bearer {op_one_login.json()['access_token']}"}
    # Notes are personal (owner-scoped, not team-scoped), so any
    # authenticated user can create one regardless of team membership -
    # unlike tasks, which need editor access to the team.
    await client.post("/api/notes", json={"title": "op_one's note"}, headers=op_one_headers)

    op_two_login = await client.post("/api/auth/login", data={"username": "op_two", "password": "pass1234"})
    op_two_headers = {"Authorization": f"Bearer {op_two_login.json()['access_token']}"}

    # op_two sees their own login plus the user.create entry that targeted
    # their own account (an admin action *about* them) - but nothing about
    # op_one or the admin's unrelated task.
    op_two_audit = await client.get("/api/audit", headers=op_two_headers)
    assert op_two_audit.status_code == 200
    op_two_entries = op_two_audit.json()
    assert {e["actor"] for e in op_two_entries} <= {"op_two", "admin"}
    assert all(e["actor"] == "op_two" or e["target"] == "op_two" for e in op_two_entries)
    assert not any(e["target"] == "op_one" or e["actor"] == "op_one" for e in op_two_entries)

    # op_one sees their own login + their own notes.create, still nothing
    # from op_two or the admin's unrelated task.
    op_one_audit = await client.get("/api/audit", headers=op_one_headers)
    op_one_entries = op_one_audit.json()
    assert all(e["actor"] == "op_one" or e["target"] == "op_one" for e in op_one_entries)
    assert "notes.create" in [e["action"] for e in op_one_entries]

    # The admin can still see the entire trail, including both operators'
    # account creation and every task.create.
    admin_audit = await client.get("/api/audit", headers=admin_headers)
    admin_actors = {e["actor"] for e in admin_audit.json()}
    assert {"admin", "op_one", "op_two"} <= admin_actors

    # When an admin acts *on* a user's account (e.g. resetting their
    # password), that entry should also show up for the affected user even
    # though they weren't the actor.
    op_one_id = next(
        u["id"]
        for u in (await client.get("/api/auth/users", headers=admin_headers)).json()
        if u["username"] == "op_one"
    )
    await client.patch(f"/api/auth/users/{op_one_id}", json={"password": "newpass99"}, headers=admin_headers)

    # A password reset invalidates that user's existing sessions - whoever
    # knew the old password (often the reason for the reset) must not keep
    # a working token. Tokens issued within the same clock second as the
    # reset are the one exception (JWT `iat` only has second resolution, so
    # a token minted moments *after* the reset would otherwise be revoked
    # too), which is exactly what happens in a test this fast - hence the
    # unconditional re-login rather than asserting a 401 here.
    relogin = await client.post("/api/auth/login", data={"username": "op_one", "password": "newpass99"})
    assert relogin.status_code == 200
    op_one_headers = {"Authorization": f"Bearer {relogin.json()['access_token']}"}

    op_one_audit_after = await client.get("/api/audit", headers=op_one_headers)
    targets_one = [e["target"] for e in op_one_audit_after.json()]
    assert "op_one" in targets_one


async def test_operator_endpoints_follow_application_editor_access(client: AsyncClient, admin_token: str, team_id: int):
    """Accounts have no site role any more: editor access on any one
    application is what unlocks the operator-gated endpoints (audit log,
    environment tags, script registration/running/scheduling)."""
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    created = await client.post(
        # A `role` here is ignored on purpose - it is not part of the schema.
        "/api/auth/users",
        json={"username": "plainviewer", "password": "pass1234", "role": "admin"},
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    assert created.json()["role"] == "viewer"
    user_id = created.json()["id"]

    login = await client.post("/api/auth/login", data={"username": "plainviewer", "password": "pass1234"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    assert login.json()["role"] == "viewer"

    # A viewer on every application can read, but not act.
    assert (await client.get("/api/calendar", headers=headers)).status_code == 200
    assert (await client.get("/api/audit", headers=headers)).status_code == 403
    assert (await client.post("/api/environment-tags", json={"name": "NOPE"}, headers=headers)).status_code == 403

    # Promote their membership on one application to editor.
    members = await client.get(f"/api/teams/{team_id}/members", headers=admin_headers)
    member = next(m for m in members.json() if m["user_id"] == user_id)
    promoted = await client.patch(
        f"/api/teams/{team_id}/members/{member['id']}",
        json={"role": "editor"},
        headers=admin_headers,
    )
    assert promoted.status_code == 200, promoted.text

    # Same account, same token, same site role - now allowed.
    assert (await client.get("/api/audit", headers=headers)).status_code == 200

    # ...but environment tags stay out of reach. They are a single global
    # taxonomy shared by every team, and renaming one rewrites the
    # `environment` column on tasks and release trains across all of them,
    # so one team's editor must not be able to reach into another team's
    # data. Reading them is still fine - nearly every page needs the list.
    blocked = await client.post("/api/environment-tags", json={"name": "SANDBOX"}, headers=headers)
    assert blocked.status_code == 403, blocked.text
    assert (await client.get("/api/environment-tags", headers=headers)).status_code == 200

    # Demoting them back to viewer takes the access away again.
    await client.patch(
        f"/api/teams/{team_id}/members/{member['id']}",
        json={"role": "viewer"},
        headers=admin_headers,
    )
    assert (await client.get("/api/audit", headers=headers)).status_code == 403
