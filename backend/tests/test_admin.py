"""Coverage for the admin-only superpage endpoints (routers/admin.py):
on-demand backup, browsing/restoring from recent backups, and the extra
integrity-check/storage diagnostics.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import AsyncClient

from app.services import db_backup as db_backup_module

pytestmark = pytest.mark.asyncio


async def _register(client: AsyncClient, admin_headers: dict, username: str, role: str) -> None:
    resp = await client.post(
        "/api/auth/users", json={"username": username, "password": "password123", "role": role}, headers=admin_headers
    )
    assert resp.status_code == 201, resp.text


async def _login(client: AsyncClient, username: str) -> dict:
    resp = await client.post("/api/auth/login", data={"username": username, "password": "password123"})
    assert resp.status_code == 200, resp.text
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


async def test_non_admin_cannot_reach_any_admin_endpoint(client: AsyncClient, admin_token: str):
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    await _register(client, admin_headers, "vieweronly", "viewer")
    viewer_headers = await _login(client, "vieweronly")

    for method, path in [
        ("GET", "/api/admin/backups"),
        ("POST", "/api/admin/backups"),
        ("POST", "/api/admin/backups/whatever.db/restore"),
        ("GET", "/api/admin/integrity-check"),
        ("GET", "/api/admin/storage"),
    ]:
        resp = await client.request(method, path, headers=viewer_headers)
        assert resp.status_code == 403, f"{method} {path}: {resp.text}"


async def test_admin_can_trigger_backup_and_list_it(client: AsyncClient, admin_token: str, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(db_backup_module, "BACKUP_DIR", tmp_path / "backups")
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    created = await client.post("/api/admin/backups", headers=admin_headers)
    assert created.status_code == 201, created.text
    assert created.json()["filename"] is not None

    listed = await client.get("/api/admin/backups", headers=admin_headers)
    assert listed.status_code == 200, listed.text
    files = listed.json()
    assert len(files) == 1
    assert files[0]["filename"] == created.json()["filename"]
    assert files[0]["size_bytes"] > 0


async def test_admin_can_restore_from_a_backup(client: AsyncClient, admin_token: str, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(db_backup_module, "BACKUP_DIR", tmp_path / "backups")
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    # Create a team so the DB has some distinguishing state, then snapshot it.
    before = await client.post(
        "/api/teams", json={"key": "before-restore", "name": "BeforeRestore"}, headers=admin_headers
    )
    assert before.status_code == 201, before.text
    snapshot = await client.post("/api/admin/backups", headers=admin_headers)
    assert snapshot.status_code == 201, snapshot.text
    snapshot_filename = snapshot.json()["filename"]

    # Mutate further state *after* the snapshot was taken.
    after = await client.post(
        "/api/teams", json={"key": "after-snapshot", "name": "AfterSnapshot"}, headers=admin_headers
    )
    assert after.status_code == 201, after.text

    restore = await client.post(f"/api/admin/backups/{snapshot_filename}/restore", headers=admin_headers)
    assert restore.status_code == 200, restore.text
    assert restore.json()["restored_from"] == snapshot_filename

    # The admin's existing JWT still works against the restored DB (the
    # admin user itself was present in both the snapshot and the live DB,
    # unaffected by the rollback) - proving the restore left the engine in
    # a fully working state rather than needing a process restart.
    teams_after = await client.get("/api/teams", headers=admin_headers)
    assert teams_after.status_code == 200, teams_after.text
    names = {t["name"] for t in teams_after.json()}
    assert "BeforeRestore" in names
    assert "AfterSnapshot" not in names

    # Restoring always takes one more safety snapshot of pre-restore state
    # first, so nothing is ever unrecoverable even from a bad restore.
    backups_after = await client.get("/api/admin/backups", headers=admin_headers)
    assert len(backups_after.json()) >= 2


async def test_restore_rejects_unknown_or_path_traversal_filename(
    client: AsyncClient, admin_token: str, tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(db_backup_module, "BACKUP_DIR", tmp_path / "backups")
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    resp = await client.post("/api/admin/backups/does-not-exist.db/restore", headers=admin_headers)
    assert resp.status_code == 400, resp.text

    # Defense in depth at the service layer itself: `restore_backup` only
    # ever matches a filename that's an exact entry from `list_backups()`
    # (never treats its argument as a filesystem path), so a traversal
    # attempt is just another "not found" rather than reading/overwriting
    # an arbitrary file - covered directly here since HTTP clients (httpx
    # included) normalize ".." segments out of a URL path before FastAPI
    # ever sees them, which would otherwise mask this at the route layer.
    result = await db_backup_module.restore_backup("../../../../etc/passwd")
    assert result.success is False


async def test_integrity_check_and_storage_report_ok(
    client: AsyncClient, admin_token: str, tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(db_backup_module, "BACKUP_DIR", tmp_path / "backups")
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    integrity = await client.get("/api/admin/integrity-check", headers=admin_headers)
    assert integrity.status_code == 200, integrity.text
    assert integrity.json()["ok"] is True

    storage = await client.get("/api/admin/storage", headers=admin_headers)
    assert storage.status_code == 200, storage.text
    body = storage.json()
    assert body["live_db_bytes"] > 0
    assert body["backup_count"] == 0


async def test_admin_can_delete_a_backup(client: AsyncClient, admin_token: str, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(db_backup_module, "BACKUP_DIR", tmp_path / "backups")
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    first = await client.post("/api/admin/backups", headers=admin_headers)
    assert first.status_code == 201, first.text
    second = await client.post("/api/admin/backups", headers=admin_headers)
    assert second.status_code == 201, second.text

    doomed = second.json()["filename"]
    survivor = first.json()["filename"]

    deleted = await client.delete(f"/api/admin/backups/{doomed}", headers=admin_headers)
    assert deleted.status_code == 204, deleted.text

    remaining = await client.get("/api/admin/backups", headers=admin_headers)
    names = [b["filename"] for b in remaining.json()]
    assert doomed not in names
    assert survivor in names

    # The live database must be completely untouched by a backup delete.
    integrity = await client.get("/api/admin/integrity-check", headers=admin_headers)
    assert integrity.json()["ok"] is True


async def test_delete_backup_rejects_unknown_filename_and_non_admins(
    client: AsyncClient, admin_token: str, tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(db_backup_module, "BACKUP_DIR", tmp_path / "backups")
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    missing = await client.delete("/api/admin/backups/nope.db", headers=admin_headers)
    assert missing.status_code == 404, missing.text

    # Same service-layer traversal guard as restore (see the note in
    # test_restore_rejects_unknown_or_path_traversal_filename for why this
    # is asserted below the HTTP layer).
    result = await db_backup_module.delete_backup("../../../../etc/passwd")
    assert result.success is False

    await _register(client, admin_headers, "notadmin", "operator")
    operator_headers = await _login(client, "notadmin")
    forbidden = await client.delete("/api/admin/backups/whatever.db", headers=operator_headers)
    assert forbidden.status_code == 403, forbidden.text
