"""Global runtime settings: read, patch, reset, and the feature toggles.

These cover the parts that are easy to get subtly wrong: that a patch is
partial (not a full overwrite), that clearing a key restores its default
rather than writing null, that a bad value is rejected without persisting
anything, and that switching a section off actually closes its API.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
async def _restore_settings(client):
    """Every test here mutates global state, so undo it afterwards."""
    yield
    from app.database import SessionLocal
    from app.services import app_settings

    async with SessionLocal() as db:
        await app_settings.reset(db, actor="test-teardown")


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_get_returns_values_fields_and_features(client, admin_token):
    resp = await client.get("/api/settings", headers=_auth(admin_token))
    assert resp.status_code == 200
    body = resp.json()

    assert set(body) >= {"settings", "overrides", "fields", "features", "mode"}
    assert body["overrides"] == {}, "a fresh install has no overrides"

    names = {f["name"] for f in body["fields"]}
    assert {"app_name", "snow_sync_enabled", "audit_retention_days"} <= names

    # Every field spec must be complete enough for the UI to render it.
    for field in body["fields"]:
        assert field["kind"] in {"boolean", "integer", "number", "string", "string_list", "map"}
        assert "default" in field

    assert set(body["features"]["enabled"]) <= set(body["features"]["all"])


async def test_anonymous_cannot_read_or_write(client):
    assert (await client.get("/api/settings")).status_code == 401
    assert (await client.patch("/api/settings", json={"app_name": "Nope"})).status_code == 401


async def test_patch_is_partial_and_records_the_override(client, admin_token):
    resp = await client.patch("/api/settings", json={"app_name": "Jarvis"}, headers=_auth(admin_token))
    assert resp.status_code == 200
    body = resp.json()

    assert body["settings"]["app_name"] == "Jarvis"
    assert body["overrides"] == {"app_name": "Jarvis"}
    # Untouched keys keep tracking their defaults rather than being frozen.
    assert "audit_retention_days" not in body["overrides"]


async def test_patch_survives_a_reread(client, admin_token):
    await client.patch("/api/settings", json={"app_name": "Jarvis"}, headers=_auth(admin_token))
    body = (await client.get("/api/settings", headers=_auth(admin_token))).json()
    assert body["settings"]["app_name"] == "Jarvis"


async def test_null_clears_an_override(client, admin_token):
    await client.patch("/api/settings", json={"app_name": "Jarvis"}, headers=_auth(admin_token))
    resp = await client.patch("/api/settings", json={"app_name": None}, headers=_auth(admin_token))

    body = resp.json()
    assert body["overrides"] == {}
    default = next(f["default"] for f in body["fields"] if f["name"] == "app_name")
    assert body["settings"]["app_name"] == default


async def test_unknown_key_is_rejected_and_nothing_is_written(client, admin_token):
    resp = await client.patch("/api/settings", json={"not_a_real_setting": 1}, headers=_auth(admin_token))
    assert resp.status_code == 422

    body = (await client.get("/api/settings", headers=_auth(admin_token))).json()
    assert body["overrides"] == {}


async def test_out_of_range_value_is_rejected(client, admin_token):
    resp = await client.patch("/api/settings", json={"snow_sync_hour_utc": 99}, headers=_auth(admin_token))
    assert resp.status_code == 422

    body = (await client.get("/api/settings", headers=_auth(admin_token))).json()
    assert body["overrides"] == {}, "a rejected patch must not persist"


async def test_reset_drops_every_override(client, admin_token):
    await client.patch(
        "/api/settings",
        json={"app_name": "Jarvis", "audit_retention_days": 45},
        headers=_auth(admin_token),
    )
    resp = await client.post("/api/settings/reset", headers=_auth(admin_token))
    assert resp.status_code == 200
    assert resp.json()["overrides"] == {}


async def test_turning_a_feature_off_closes_its_api(client, admin_token):
    # Sanity check: the section answers before we touch anything.
    assert (await client.get("/api/notes", headers=_auth(admin_token))).status_code == 200

    await client.patch("/api/settings", json={"features": {"notes": False}}, headers=_auth(admin_token))
    assert (await client.get("/api/notes", headers=_auth(admin_token))).status_code == 404

    # And turning it back on restores it - nothing was deleted.
    await client.patch("/api/settings", json={"features": {"notes": True}}, headers=_auth(admin_token))
    assert (await client.get("/api/notes", headers=_auth(admin_token))).status_code == 200


async def test_feature_toggle_shows_up_in_the_public_config(client, admin_token):
    await client.patch("/api/settings", json={"features": {"freezes": False}}, headers=_auth(admin_token))
    config = (await client.get("/api/system/config")).json()
    assert "freezes" not in config["features"]


async def test_unknown_feature_name_is_rejected(client, admin_token):
    resp = await client.patch("/api/settings", json={"features": {"teleportation": True}}, headers=_auth(admin_token))
    assert resp.status_code == 422


async def test_branding_flows_through_to_the_public_config(client, admin_token):
    await client.patch(
        "/api/settings",
        json={"app_name": "Jarvis", "app_tagline": "Ops Console"},
        headers=_auth(admin_token),
    )
    config = (await client.get("/api/system/config")).json()
    assert config["app_name"] == "Jarvis"
    assert config["app_tagline"] == "Ops Console"


async def test_public_config_exposes_the_ui_knobs(client):
    config = (await client.get("/api/system/config")).json()
    ui = config["ui"]
    assert {"system_poll_seconds", "freeze_poll_seconds", "audit_page_size"} <= set(ui)
    assert all(isinstance(v, (int, float)) for v in ui.values())


async def test_freeze_environment_list_drives_classification(client, admin_token):
    """`freeze_environments` feeds `_classify_environments`, so narrowing it
    has to actually stop the dropped environment being detected."""
    from app.services import snow_sync

    assert "cert" in snow_sync._classify_environments("Sabre CERT Environment Freeze")

    resp = await client.patch("/api/settings", json={"freeze_environments": ["prod"]}, headers=_auth(admin_token))
    assert resp.status_code == 200
    assert resp.json()["settings"]["freeze_environments"] == ["prod"]

    assert "cert" not in snow_sync._classify_environments("Sabre CERT Environment Freeze")
    assert "prod" in snow_sync._classify_environments("Sabre PROD Environment Freeze")


async def test_stored_retired_keys_are_ignored_on_load(client, admin_token):
    """A row written before the Runner was removed still carries its knobs
    and the `runner` feature switch. Loading it must drop just those, not
    discard the whole row (and every still-valid customisation with it)."""
    from app.database import SessionLocal
    from app.models.app_setting import SINGLETON_ID, AppSetting
    from app.services import app_settings

    legacy = {
        "app_name": "Jarvis",
        "repo_run_log_retention_days": 7,
        "ui_runner_history_limit": 50,
        "features": {"runner": False, "notes": False},
    }
    async with SessionLocal() as db:
        row = await db.get(AppSetting, SINGLETON_ID)
        if row is None:
            db.add(AppSetting(id=SINGLETON_ID, data=legacy, updated_by="test"))
        else:
            row.data = legacy
        await db.commit()
        loaded = await app_settings.load(db)

    assert loaded.app_name == "Jarvis"
    assert loaded.features == {"notes": False}
    assert app_settings.stored_overrides() == {"app_name": "Jarvis", "features": {"notes": False}}

    # The next save merges onto the cleaned row and must validate.
    resp = await client.patch("/api/settings", json={"app_tagline": "Ops"}, headers=_auth(admin_token))
    assert resp.status_code == 200, resp.text
