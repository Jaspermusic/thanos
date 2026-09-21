"""Coverage for the off-site (GCS bucket) backup service and its admin API.

Nothing here shells out to a real `gcloud` or touches a real bucket: the
`fake_bucket` fixture replaces `cloud_backup.run_gcloud` with an emulator
backed by a temp directory, which lets the *interesting* paths - a full
push -> restore round trip, checksum verification, retention pruning,
permission errors - be tested deterministically and offline.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import tarfile
from pathlib import Path

import pytest
from httpx import AsyncClient

from app.config import settings
from app.services import cloud_backup
from app.services import db_backup as db_backup_module
from app.services.cloud_backup import CloudBackupError, CommandResult

BUCKET_URI = "gs://test-bucket/atsev2/thanos-data"


class FakeBucket:
    """Stand-in for the bits of `gcloud storage` this app uses - `cp`, `rm`
    and `ls -l` - backed by a local directory.

    It receives the argument list *after* the `gcloud --quiet storage`
    prefix, exactly as `run_gcloud` does, and deliberately rejects the
    legacy `-q` short flag so a stale invocation fails loudly here
    instead of at 3am against a real bucket."""

    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.calls: list[list[str]] = []
        self.fail_next: str | None = None

    def _local(self, uri: str) -> Path:
        return self.root / uri.rsplit("/", 1)[-1]

    async def run(self, args: list[str], timeout: int | None = None) -> CommandResult:
        del timeout
        self.calls.append(args)
        if self.fail_next is not None:
            message, self.fail_next = self.fail_next, None
            return CommandResult(ok=False, stderr=message, returncode=1)

        assert "-q" not in args, "-q is not a gcloud flag; gcloud takes a global --quiet instead"
        argv = list(args)
        verb = argv[0]

        if verb == "cp":
            source, dest = argv[1], argv[2]
            src_path = self._local(source) if source.startswith("gs://") else Path(source)
            dst_path = self._local(dest) if dest.startswith("gs://") else Path(dest)
            if not src_path.is_file():
                return CommandResult(ok=False, stderr=f"CommandException: No URLs matched: {source}", returncode=1)
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_path, dst_path)
            return CommandResult(ok=True)

        if verb == "rm":
            target = self._local(argv[1])
            if not target.is_file():
                return CommandResult(ok=False, stderr="CommandException: No URLs matched", returncode=1)
            target.unlink()
            return CommandResult(ok=True)

        if verb == "ls":
            files = sorted(p for p in self.root.glob("*.tar.gz"))
            if not files:
                # Exactly what `gcloud storage ls` writes to stderr, and exit
                # 1, when a glob matches nothing - the "no backups yet" case
                # that list_objects has to read as empty, not broken.
                return CommandResult(
                    ok=False, stderr="ERROR: (gcloud.storage.ls) One or more URLs matched no objects.", returncode=1
                )
            lines = [
                f"{p.stat().st_size:>10}  2026-07-30T10:00:00Z  gs://test-bucket/atsev2/thanos-data/{p.name}"
                for p in files
            ]
            lines.append(f"TOTAL: {len(files)} objects, 1 bytes")
            return CommandResult(ok=True, stdout="\n".join(lines) + "\n")

        return CommandResult(ok=False, stderr=f"unsupported verb {verb}", returncode=2)


async def _fake_gcloud_version() -> CommandResult:
    """`gcloud version` is a top-level command, not a `storage` sub-command,
    so it does not go through `run_gcloud` and needs its own stub."""
    return CommandResult(ok=True, stdout="Google Cloud SDK 570.0.0\n")


@pytest.fixture
def fake_bucket(tmp_path: Path, monkeypatch) -> FakeBucket:
    bucket = FakeBucket(tmp_path / "bucket")
    monkeypatch.setattr(cloud_backup, "run_gcloud", bucket.run)
    monkeypatch.setattr(cloud_backup, "_gcloud_binary", lambda: "/usr/bin/gcloud")
    monkeypatch.setattr(cloud_backup, "gcloud_version", _fake_gcloud_version)
    # Keep every file this test writes inside tmp_path - never the real
    # thanos_data/ directories.
    monkeypatch.setattr(db_backup_module, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(settings, "quarantine_dir", tmp_path / "quarantine")
    return bucket


async def _admin_headers(client: AsyncClient, token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _configure(client: AsyncClient, token: str, **overrides) -> dict:
    payload = {"bucket_uri": BUCKET_URI, "enabled": True, **overrides}
    resp = await client.put("/api/admin/cloud/settings", json=payload, headers=await _admin_headers(client, token))
    assert resp.status_code == 200, resp.text
    return resp.json()


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------


def test_normalize_uri_accepts_bucket_and_prefix():
    assert cloud_backup.normalize_uri("gs://my-bucket/atsev2/thanos-data/") == "gs://my-bucket/atsev2/thanos-data"
    assert cloud_backup.normalize_uri("  gs://my-bucket  ") == "gs://my-bucket"


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "my-bucket/path",
        "s3://my-bucket/path",
        "gs://my-bucket/path; rm -rf /",
        "gs://my-bucket/../escape",
        "gs://MY-BUCKET/path",
    ],
)
def test_normalize_uri_rejects_junk(bad: str):
    with pytest.raises(CloudBackupError):
        cloud_backup.normalize_uri(bad)


@pytest.mark.parametrize(
    "bad",
    [
        "../../etc/passwd",
        "thanos-data-*.tar.gz",
        "thanos-data-x.tar.gz/../other",
        "some-other-app.tar.gz",
        "",
    ],
)
def test_validate_object_name_rejects_anything_unexpected(bad: str):
    """A name that reaches delete/restore must look exactly like something
    this module wrote - no traversal, no wildcards that gcloud would expand
    into every object in the bucket."""
    with pytest.raises(CloudBackupError):
        cloud_backup.validate_object_name(bad)


def test_parse_ls_long_pins_latest_first_and_ignores_noise():
    output = "\n".join(
        [
            "WARNING: some unrelated gcloud chatter",
            "      1024  2026-07-30T09:00:00Z  gs://b/p/thanos-data-20260730-090000Z.tar.gz",
            "      2048  2026-07-30T12:00:00Z  gs://b/p/thanos-data-20260730-120000Z.tar.gz",
            "      2048  2026-07-30T12:00:05Z  gs://b/p/thanos-data-latest.tar.gz",
            "      4096  2026-07-30T12:00:00Z  gs://b/p/someone-elses-file.tar.gz",
            "TOTAL: 4 objects, 9216 bytes",
        ]
    )
    objects = cloud_backup.parse_ls_long(output)
    assert [o.name for o in objects] == [
        "thanos-data-latest.tar.gz",
        "thanos-data-20260730-120000Z.tar.gz",
        "thanos-data-20260730-090000Z.tar.gz",
    ]
    assert objects[0].is_latest is True
    assert objects[1].size_bytes == 2048


# --------------------------------------------------------------------------
# Archive build / verify
# --------------------------------------------------------------------------


async def test_archive_round_trip_carries_the_database_and_manifest(client: AsyncClient, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "quarantine_dir", tmp_path / "quarantine")
    settings.quarantine_dir.mkdir(parents=True, exist_ok=True)
    (settings.quarantine_dir / "team-export.json").write_text('{"kept": true}', encoding="utf-8")

    archive, manifest = await cloud_backup.build_archive(tmp_path / "build", "test")

    assert archive.is_file()
    assert manifest["db_sha256"]
    assert manifest["table_counts"]["users"] >= 1
    assert manifest["quarantine_files"] == ["team-export.json"]

    db_path, read_back = cloud_backup.extract_archive(archive, tmp_path / "unpacked")
    assert db_path.is_file()
    assert read_back["db_sha256"] == manifest["db_sha256"]
    assert (tmp_path / "unpacked" / "quarantine" / "team-export.json").is_file()


async def test_extract_archive_rejects_a_corrupted_database(client: AsyncClient, tmp_path: Path, monkeypatch):
    """The checksum recorded at backup time is what stands between a
    truncated download and a wiped-out live database."""
    monkeypatch.setattr(settings, "quarantine_dir", tmp_path / "quarantine")
    archive, manifest = await cloud_backup.build_archive(tmp_path / "build", "test")

    # Rebuild the archive with the same manifest but different DB bytes.
    staging = tmp_path / "tamper"
    staging.mkdir()
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(staging, filter="data")
    (staging / "thanos.db").write_bytes(b"not a database at all")
    tampered = tmp_path / "tampered.tar.gz"
    with tarfile.open(tampered, "w:gz") as tar:
        tar.add(staging / "manifest.json", arcname="manifest.json")
        tar.add(staging / "thanos.db", arcname="thanos.db")

    with pytest.raises(CloudBackupError, match="checksum"):
        cloud_backup.extract_archive(tampered, tmp_path / "unpacked")
    assert manifest["db_sha256"]


def test_extract_archive_rejects_a_foreign_database(tmp_path: Path):
    """Restoring some other project's SQLite file would silently wipe every
    user out and boot an empty app - fail loudly instead."""
    foreign = tmp_path / "thanos.db"
    with sqlite3.connect(foreign) as conn:
        conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
    archive = tmp_path / "foreign.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(foreign, arcname="thanos.db")

    with pytest.raises(CloudBackupError, match="does not look like a Thanos backup"):
        cloud_backup.extract_archive(archive, tmp_path / "unpacked")


# --------------------------------------------------------------------------
# API: settings + permissions
# --------------------------------------------------------------------------


async def test_status_seeds_defaults_from_environment(client: AsyncClient, admin_token: str, fake_bucket: FakeBucket):
    resp = await client.get("/api/admin/cloud/status", headers=await _admin_headers(client, admin_token))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["interval_hours"] == settings.cloud_backup_interval_hours
    assert body["bucket_uri"] == settings.cloud_backup_uri.rstrip("/")
    assert body["last_success_at"] is None


async def test_cloud_endpoints_are_admin_only(client: AsyncClient, admin_token: str, fake_bucket: FakeBucket):
    headers = await _admin_headers(client, admin_token)
    created = await client.post(
        "/api/auth/users",
        json={"username": "viewer1", "password": "viewer-pass-123", "role": "viewer"},
        headers=headers,
    )
    assert created.status_code in (200, 201), created.text
    login = await client.post("/api/auth/login", data={"username": "viewer1", "password": "viewer-pass-123"})
    viewer_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    for method, path in [
        ("get", "/api/admin/cloud/status"),
        ("get", "/api/admin/cloud/objects"),
        ("post", "/api/admin/cloud/push"),
        ("post", "/api/admin/cloud/check"),
    ]:
        resp = await getattr(client, method)(path, headers=viewer_headers)
        assert resp.status_code == 403, f"{path} -> {resp.status_code}"


async def test_settings_reject_an_invalid_bucket_uri(client: AsyncClient, admin_token: str, fake_bucket: FakeBucket):
    resp = await client.put(
        "/api/admin/cloud/settings",
        json={"bucket_uri": "not-a-bucket"},
        headers=await _admin_headers(client, admin_token),
    )
    assert resp.status_code == 400
    assert "valid bucket destination" in resp.json()["detail"]


async def test_settings_persist_and_are_audited(client: AsyncClient, admin_token: str, fake_bucket: FakeBucket):
    headers = await _admin_headers(client, admin_token)
    body = await _configure(client, admin_token, interval_hours=6, keep=10)
    assert body["bucket_uri"] == BUCKET_URI
    assert body["interval_hours"] == 6
    assert body["keep"] == 10

    again = await client.get("/api/admin/cloud/status", headers=headers)
    assert again.json()["interval_hours"] == 6

    audit_log = await client.get("/api/audit", headers=headers)
    actions = [entry["action"] for entry in audit_log.json()]
    assert "admin.cloud_backup_settings" in actions


async def test_settings_reject_an_out_of_range_interval(client: AsyncClient, admin_token: str, fake_bucket: FakeBucket):
    resp = await client.put(
        "/api/admin/cloud/settings",
        json={"interval_hours": 999},
        headers=await _admin_headers(client, admin_token),
    )
    assert resp.status_code == 422


# --------------------------------------------------------------------------
# API: push / list / delete / restore
# --------------------------------------------------------------------------


async def test_push_uploads_an_archive_and_refreshes_latest(
    client: AsyncClient, admin_token: str, fake_bucket: FakeBucket
):
    headers = await _admin_headers(client, admin_token)
    await _configure(client, admin_token)

    resp = await client.post("/api/admin/cloud/push", headers=headers)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["object_name"].startswith("thanos-data-")
    assert body["size_bytes"] > 0

    names = {p.name for p in fake_bucket.root.glob("*.tar.gz")}
    assert body["object_name"] in names
    assert cloud_backup.LATEST_NAME in names

    status = (await client.get("/api/admin/cloud/status", headers=headers)).json()
    assert status["last_success_at"] is not None
    assert status["last_error"] == ""
    assert status["last_object"] == body["object_name"]
    # Timestamps must carry an explicit UTC marker or browsers read them as
    # local time and every "last backup" reading silently shifts.
    assert status["last_success_at"].endswith("+00:00")


async def test_push_failure_is_reported_and_recorded(client: AsyncClient, admin_token: str, fake_bucket: FakeBucket):
    headers = await _admin_headers(client, admin_token)
    await _configure(client, admin_token)
    fake_bucket.fail_next = "AccessDeniedException: 403 does not have storage.objects.create access"

    resp = await client.post("/api/admin/cloud/push", headers=headers)
    assert resp.status_code == 400
    assert "Storage Object Admin" in resp.json()["detail"]

    status = (await client.get("/api/admin/cloud/status", headers=headers)).json()
    assert "403" in status["last_error"]
    assert status["last_success_at"] is None
    assert status["last_run_at"] is not None


async def test_objects_listing_is_empty_before_any_backup(
    client: AsyncClient, admin_token: str, fake_bucket: FakeBucket
):
    """gcloud reports an empty prefix as a hard error - that's a normal
    state, not something to show the admin as a failure."""
    await _configure(client, admin_token)
    resp = await client.get("/api/admin/cloud/objects", headers=await _admin_headers(client, admin_token))
    assert resp.status_code == 200
    assert resp.json() == []


async def test_push_prunes_beyond_the_retention_limit(client: AsyncClient, admin_token: str, fake_bucket: FakeBucket):
    headers = await _admin_headers(client, admin_token)
    await _configure(client, admin_token, keep=2)

    for _ in range(4):
        resp = await client.post("/api/admin/cloud/push", headers=headers)
        assert resp.status_code == 201, resp.text

    objects = (await client.get("/api/admin/cloud/objects", headers=headers)).json()
    timestamped = [o for o in objects if not o["is_latest"]]
    assert len(timestamped) == 2
    # The fixed pointer is never a prune candidate.
    assert any(o["is_latest"] for o in objects)


async def test_delete_object_rejects_a_hostile_name(client: AsyncClient, admin_token: str, fake_bucket: FakeBucket):
    await _configure(client, admin_token)
    resp = await client.delete(
        "/api/admin/cloud/objects/thanos-data-*.tar.gz",
        headers=await _admin_headers(client, admin_token),
    )
    assert resp.status_code == 400
    assert not any(call and call[0] == "rm" for call in fake_bucket.calls)


async def test_delete_object_removes_it_from_the_bucket(client: AsyncClient, admin_token: str, fake_bucket: FakeBucket):
    headers = await _admin_headers(client, admin_token)
    await _configure(client, admin_token)
    pushed = (await client.post("/api/admin/cloud/push", headers=headers)).json()

    resp = await client.delete(f"/api/admin/cloud/objects/{pushed['object_name']}", headers=headers)
    assert resp.status_code == 204
    assert not (fake_bucket.root / pushed["object_name"]).exists()

    audit_log = await client.get("/api/audit", headers=headers)
    assert "admin.cloud_backup_deleted" in [entry["action"] for entry in audit_log.json()]


async def test_restore_requires_the_exact_object_name_as_confirmation(
    client: AsyncClient, admin_token: str, fake_bucket: FakeBucket
):
    headers = await _admin_headers(client, admin_token)
    await _configure(client, admin_token)
    pushed = (await client.post("/api/admin/cloud/push", headers=headers)).json()

    resp = await client.post(
        f"/api/admin/cloud/objects/{pushed['object_name']}/restore",
        json={"confirm_object": "whatever"},
        headers=headers,
    )
    assert resp.status_code == 400
    assert "Confirmation text" in resp.json()["detail"]


async def test_full_round_trip_restores_data_created_before_the_backup(
    client: AsyncClient, admin_token: str, fake_bucket: FakeBucket
):
    """The scenario the whole feature exists for: back everything up, lose
    it, pull it back from the bucket."""
    headers = await _admin_headers(client, admin_token)
    await _configure(client, admin_token)

    created = await client.post("/api/teams", json={"key": "pre-backup", "name": "Pre Backup Team"}, headers=headers)
    assert created.status_code == 201, created.text

    pushed = (await client.post("/api/admin/cloud/push", headers=headers)).json()

    # Now lose it - delete the team after the backup was taken.
    deleted = await client.delete(f"/api/teams/{created.json()['id']}", headers=headers)
    assert deleted.status_code in (200, 204), deleted.text
    keys_now = [t["key"] for t in (await client.get("/api/teams", headers=headers)).json()]
    assert "pre-backup" not in keys_now

    restore = await client.post(
        f"/api/admin/cloud/objects/{pushed['object_name']}/restore",
        json={"confirm_object": pushed["object_name"]},
        headers=headers,
    )
    assert restore.status_code == 200, restore.text
    assert restore.json()["object_name"] == pushed["object_name"]

    keys_after = [t["key"] for t in (await client.get("/api/teams", headers=headers)).json()]
    assert "pre-backup" in keys_after


async def test_restore_latest_needs_no_object_name(client: AsyncClient, admin_token: str, fake_bucket: FakeBucket):
    """The new-server path: an admin who has never seen this bucket before
    can recover without knowing any filenames."""
    headers = await _admin_headers(client, admin_token)
    await _configure(client, admin_token)
    await client.post("/api/admin/cloud/push", headers=headers)

    rejected = await client.post("/api/admin/cloud/restore-latest", json={"confirm_object": "yes"}, headers=headers)
    assert rejected.status_code == 400

    resp = await client.post("/api/admin/cloud/restore-latest", json={"confirm_object": "RESTORE"}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["object_name"] == cloud_backup.LATEST_NAME


async def test_restore_latest_without_any_backups_explains_itself(
    client: AsyncClient, admin_token: str, fake_bucket: FakeBucket
):
    await _configure(client, admin_token)
    resp = await client.post(
        "/api/admin/cloud/restore-latest",
        json={"confirm_object": "RESTORE"},
        headers=await _admin_headers(client, admin_token),
    )
    assert resp.status_code == 400
    assert "no backups in the bucket" in resp.json()["detail"].lower()


async def test_download_streams_the_archive_to_the_admin(
    client: AsyncClient, admin_token: str, fake_bucket: FakeBucket
):
    headers = await _admin_headers(client, admin_token)
    await _configure(client, admin_token)
    pushed = (await client.post("/api/admin/cloud/push", headers=headers)).json()

    resp = await client.get(f"/api/admin/cloud/objects/{pushed['object_name']}/download", headers=headers)
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/gzip"
    assert len(resp.content) == pushed["size_bytes"]


async def test_check_access_probes_read_write_and_delete(
    client: AsyncClient, admin_token: str, fake_bucket: FakeBucket
):
    """A plain `ls` passes with read-only credentials and then fails three
    hours later inside a cron job - so the check actually writes."""
    headers = await _admin_headers(client, admin_token)
    await _configure(client, admin_token)

    resp = await client.post("/api/admin/cloud/check", headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    names = [check["name"] for check in body["checks"]]
    assert {"list objects", "write objects", "read objects", "delete objects"} <= set(names)
    # The probe object must not be left behind in the bucket.
    assert not list(fake_bucket.root.glob("*accesscheck*"))


async def test_disabled_scheduled_job_does_not_upload(client: AsyncClient, admin_token: str, fake_bucket: FakeBucket):
    """The job re-reads its own enabled flag at run time, so a tick that
    races an admin switching it off can't produce an unwanted upload."""
    from app.services.scheduler import cloud_backup_job

    await _configure(client, admin_token, enabled=False)
    await cloud_backup_job()
    assert list(fake_bucket.root.glob("*.tar.gz")) == []

    await _configure(client, admin_token, enabled=True)
    await cloud_backup_job()
    assert len(list(fake_bucket.root.glob("*.tar.gz"))) == 2  # archive + latest pointer


async def test_manifest_is_human_readable_json(client: AsyncClient, tmp_path: Path, monkeypatch):
    """Someone recovering by hand from a bucket, with no Thanos running,
    must be able to see what an archive holds using only tar and cat."""
    monkeypatch.setattr(settings, "quarantine_dir", tmp_path / "quarantine")
    archive, _ = await cloud_backup.build_archive(tmp_path / "build", "test")
    with tarfile.open(archive, "r:gz") as tar:
        member = tar.extractfile("manifest.json")
        assert member is not None
        manifest = json.loads(member.read().decode("utf-8"))
    assert manifest["app"] == settings.app_name
    assert manifest["db_filename"] == "thanos.db"
    assert "created_at" in manifest
