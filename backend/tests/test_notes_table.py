"""Coverage for the spreadsheet-style table that can be attached to a note
(`Note.table_data` + the NoteTable pydantic schema).
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.asyncio


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _new_note(client: AsyncClient, headers: dict, title: str = "Table note") -> int:
    resp = await client.post("/api/notes", json={"title": title}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


SAMPLE_TABLE = {
    "columns": [
        {"id": "c1", "label": "CR", "width": 200},
        {"id": "c2", "label": "Status", "width": 120},
    ],
    "rows": [
        {"id": "r1", "height": 32, "cells": {"c1": "CHG123", "c2": "Approved"}},
        {"id": "r2", "height": 48, "cells": {"c1": "CHG124", "c2": "Pending"}},
    ],
}


async def test_new_notes_have_no_table_by_default(client: AsyncClient, admin_token: str):
    headers = _auth(admin_token)
    note_id = await _new_note(client, headers)
    resp = await client.get(f"/api/notes/{note_id}", headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["table_data"] is None


async def test_attach_read_back_and_remove_a_table(client: AsyncClient, admin_token: str):
    headers = _auth(admin_token)
    note_id = await _new_note(client, headers)

    saved = await client.patch(f"/api/notes/{note_id}", json={"table_data": SAMPLE_TABLE}, headers=headers)
    assert saved.status_code == 200, saved.text
    table = saved.json()["table_data"]
    assert [c["label"] for c in table["columns"]] == ["CR", "Status"]
    assert table["rows"][0]["cells"]["c1"] == "CHG123"
    assert table["rows"][1]["height"] == 48

    # Survives a round trip through the list endpoint too.
    listed = await client.get("/api/notes", headers=headers)
    listed_note = next(n for n in listed.json() if n["id"] == note_id)
    assert listed_note["table_data"]["columns"][0]["width"] == 200

    removed = await client.patch(f"/api/notes/{note_id}", json={"table_data": None}, headers=headers)
    assert removed.status_code == 200, removed.text
    assert removed.json()["table_data"] is None


async def test_updating_other_fields_leaves_the_table_untouched(client: AsyncClient, admin_token: str):
    headers = _auth(admin_token)
    note_id = await _new_note(client, headers)
    await client.patch(f"/api/notes/{note_id}", json={"table_data": SAMPLE_TABLE}, headers=headers)

    # A title-only PATCH must not be read as "remove the table" - the
    # field simply wasn't sent (exclude_unset), which is different from
    # sending an explicit null.
    resp = await client.patch(f"/api/notes/{note_id}", json={"title": "Renamed"}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["title"] == "Renamed"
    assert resp.json()["table_data"] is not None
    assert len(resp.json()["table_data"]["rows"]) == 2


async def test_column_and_row_defaults_are_materialized(client: AsyncClient, admin_token: str):
    """A client may send a column with no explicit width (or a row with no
    height/cells) - the stored table must come back with the schema
    defaults filled in, not with the keys missing."""
    headers = _auth(admin_token)
    note_id = await _new_note(client, headers)

    minimal = {"columns": [{"id": "c1", "label": "Only"}], "rows": [{"id": "r1"}]}
    resp = await client.patch(f"/api/notes/{note_id}", json={"table_data": minimal}, headers=headers)
    assert resp.status_code == 200, resp.text
    table = resp.json()["table_data"]
    assert table["columns"][0]["width"] == 160
    assert table["rows"][0]["height"] == 32
    assert table["rows"][0]["cells"] == {}


async def test_table_rejects_duplicate_ids_and_out_of_range_sizes(client: AsyncClient, admin_token: str):
    headers = _auth(admin_token)
    note_id = await _new_note(client, headers)

    dupe_columns = {"columns": [{"id": "c1"}, {"id": "c1"}], "rows": []}
    resp = await client.patch(f"/api/notes/{note_id}", json={"table_data": dupe_columns}, headers=headers)
    assert resp.status_code == 422, resp.text

    dupe_rows = {"columns": [{"id": "c1"}], "rows": [{"id": "r1"}, {"id": "r1"}]}
    resp = await client.patch(f"/api/notes/{note_id}", json={"table_data": dupe_rows}, headers=headers)
    assert resp.status_code == 422, resp.text

    absurd_width = {"columns": [{"id": "c1", "width": 99999}], "rows": []}
    resp = await client.patch(f"/api/notes/{note_id}", json={"table_data": absurd_width}, headers=headers)
    assert resp.status_code == 422, resp.text

    no_columns = {"columns": [], "rows": []}
    resp = await client.patch(f"/api/notes/{note_id}", json={"table_data": no_columns}, headers=headers)
    assert resp.status_code == 422, resp.text


async def test_another_user_cannot_read_or_write_someone_elses_table(client: AsyncClient, admin_token: str):
    admin_headers = _auth(admin_token)
    note_id = await _new_note(client, admin_headers, title="Private table")
    await client.patch(f"/api/notes/{note_id}", json={"table_data": SAMPLE_TABLE}, headers=admin_headers)

    created = await client.post(
        "/api/auth/users",
        json={"username": "tableintruder", "password": "password123", "role": "viewer"},
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    login = await client.post("/api/auth/login", data={"username": "tableintruder", "password": "password123"})
    intruder = _auth(login.json()["access_token"])

    assert (await client.get(f"/api/notes/{note_id}", headers=intruder)).status_code == 404
    assert (
        await client.patch(f"/api/notes/{note_id}", json={"table_data": SAMPLE_TABLE}, headers=intruder)
    ).status_code == 404


async def test_table_update_does_not_dump_every_cell_into_the_audit_log(client: AsyncClient, admin_token: str):
    headers = _auth(admin_token)
    note_id = await _new_note(client, headers)
    await client.patch(f"/api/notes/{note_id}", json={"table_data": SAMPLE_TABLE}, headers=headers)

    audit = await client.get("/api/audit?limit=50", headers=headers)
    assert audit.status_code == 200, audit.text
    entry = next(e for e in audit.json() if e["action"] == "notes.update")
    # Shape only - no cell contents.
    assert entry["detail"]["table_data"] == {"columns": 2, "rows": 2}
    assert "CHG123" not in str(entry["detail"])
