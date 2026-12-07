"""Unit + API tests for the ServiceNow freeze-calendar sync feature.

Network calls are always mocked (via monkeypatch on
app.services.snow_sync.fetch_freeze_windows) - we never want a test run to
depend on reaching the real sabre.service-now.com."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient

from app.services.snow_sync import _classify_environments, _parse_span_datetime


def test_classify_environments_prod_only():
    assert _classify_environments("Sabre PROD Environment Holiday Freeze") == ["prod"]


def test_classify_environments_cert_only():
    assert _classify_environments("Sabre CERT and INT Disaster Recovery Drill") == ["cert"]


def test_classify_environments_both():
    assert _classify_environments("DST Change Freeze - Sabre Cert/Prod Environment Freeze") == ["prod", "cert"]


def test_classify_environments_neither_dropped():
    assert _classify_environments("Compass Customer Event (formerly EAB)") == []


def test_classify_environments_canceled_dropped():
    assert _classify_environments("CANCELED - FREEZE - ServiceNow Production instance patching to Zurich") == []


def test_parse_span_datetime_valid():
    dt = _parse_span_datetime("20260818T000000Z")
    assert dt == datetime(2026, 8, 18, 0, 0, 0, tzinfo=dt.tzinfo)


def test_parse_span_datetime_invalid_returns_none():
    assert _parse_span_datetime("not-a-date") is None
    assert _parse_span_datetime(None) is None
    assert _parse_span_datetime("") is None


@pytest.mark.asyncio
async def test_freezes_require_auth(client: AsyncClient):
    resp = await client.get("/api/freezes")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_sync_endpoint_reports_disabled_when_no_credentials(client: AsyncClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.post("/api/freezes/sync", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is False


@pytest.mark.asyncio
async def test_sync_endpoint_persists_windows(client: AsyncClient, admin_token: str, monkeypatch, runtime_settings):
    from app import config as config_module
    from app.services import snow_sync

    # The kill switch is a runtime setting now; the env var only seeds it.
    runtime_settings(snow_sync_enabled=True)
    monkeypatch.setattr(config_module.settings, "snow_base_url", "https://snow.example.com")
    monkeypatch.setattr(config_module.settings, "snow_api_username", "test-user")
    monkeypatch.setattr(config_module.settings, "snow_api_password", "test-pass")

    async def fake_fetch():
        return [
            {
                "schedule_sys_id": "sched-1",
                "span_sys_id": "span-1",
                "name": "Sabre PROD Environment Holiday Freeze",
                "environment": "prod",
                "start_at": datetime(2026, 12, 18, 6, 1, 0),
                "end_at": datetime(2027, 1, 5, 0, 59, 59),
            },
            {
                "schedule_sys_id": "sched-1",
                "span_sys_id": "span-1",
                "name": "Sabre PROD Environment Holiday Freeze",
                "environment": "cert",
                "start_at": datetime(2026, 12, 18, 6, 1, 0),
                "end_at": datetime(2027, 1, 5, 0, 59, 59),
            },
        ]

    monkeypatch.setattr(snow_sync, "fetch_freeze_windows", fake_fetch)

    headers = {"Authorization": f"Bearer {admin_token}"}
    sync_resp = await client.post("/api/freezes/sync", headers=headers)
    assert sync_resp.status_code == 200
    assert sync_resp.json()["success"] is True
    assert sync_resp.json()["windows_count"] == 2

    list_resp = await client.get(
        "/api/freezes",
        headers=headers,
        params={"start": "2026-12-01T00:00:00", "end": "2027-02-01T00:00:00"},
    )
    assert list_resp.status_code == 200
    windows = list_resp.json()
    assert len(windows) == 2
    assert {w["environment"] for w in windows} == {"prod", "cert"}


@pytest.mark.asyncio
async def test_sync_reports_missing_base_url_clearly(
    client: AsyncClient, admin_token: str, monkeypatch, runtime_settings
):
    """A blank base URL used to surface as httpx's "Request URL is missing an
    'http://' or 'https://' protocol", which points at the HTTP client rather
    than at the one setting the operator has to fix."""
    from app import config as config_module

    runtime_settings(snow_sync_enabled=True)
    monkeypatch.setattr(config_module.settings, "snow_base_url", "")
    monkeypatch.setattr(config_module.settings, "snow_api_username", "test-user")
    monkeypatch.setattr(config_module.settings, "snow_api_password", "test-pass")

    headers = {"Authorization": f"Bearer {admin_token}"}
    body = (await client.post("/api/freezes/sync", headers=headers)).json()
    assert body["success"] is False
    assert "THANOS_SNOW_BASE_URL" in body["message"]
    assert "protocol" not in body["message"]


@pytest.mark.asyncio
async def test_sync_rejects_base_url_without_scheme(
    client: AsyncClient, admin_token: str, monkeypatch, runtime_settings
):
    from app import config as config_module

    runtime_settings(snow_sync_enabled=True)
    monkeypatch.setattr(config_module.settings, "snow_base_url", "sabre.service-now.com")
    monkeypatch.setattr(config_module.settings, "snow_api_username", "test-user")
    monkeypatch.setattr(config_module.settings, "snow_api_password", "test-pass")

    headers = {"Authorization": f"Bearer {admin_token}"}
    body = (await client.post("/api/freezes/sync", headers=headers)).json()
    assert body["success"] is False
    assert "http://" in body["message"]


# --- floating (non-"Z") span times -------------------------------------
# ServiceNow emits two timestamp shapes from cmn_schedule_span. Only the
# absolute-UTC one used to parse, so every floating span was dropped - about
# a third of the real instance's windows, including enterprise production
# freezes. These lock in that both shapes survive.


def test_parse_span_datetime_accepts_floating_time():
    from zoneinfo import ZoneInfo

    from app.services.snow_sync import _parse_span_datetime

    dt = _parse_span_datetime("20271210T190000", ZoneInfo("US/Central"))
    assert dt is not None, "a span without a trailing Z must not be dropped"
    # Fri 19:00 US/Central is 01:00 UTC the next day (CST, UTC-6).
    assert dt.astimezone(timezone.utc) == datetime(2027, 12, 11, 1, 0, tzinfo=timezone.utc)


def test_parse_span_datetime_floating_defaults_to_utc_without_zone():
    from app.services.snow_sync import _parse_span_datetime

    dt = _parse_span_datetime("20271210T190000")
    assert dt == datetime(2027, 12, 10, 19, 0, tzinfo=timezone.utc)


def test_parse_span_datetime_z_suffix_is_always_utc():
    """A Z-suffixed value is absolute and must ignore the schedule zone."""
    from zoneinfo import ZoneInfo

    from app.services.snow_sync import _parse_span_datetime

    dt = _parse_span_datetime("20261017T110000Z", ZoneInfo("US/Central"))
    assert dt == datetime(2026, 10, 17, 11, 0, tzinfo=timezone.utc)


def test_parse_span_datetime_rejects_garbage():
    from app.services.snow_sync import _parse_span_datetime

    assert _parse_span_datetime("not-a-date") is None
    assert _parse_span_datetime("") is None
    assert _parse_span_datetime(None) is None


def test_resolve_timezone_falls_back_instead_of_raising():
    """An unknown zone must degrade to a usable tz, never drop the freeze."""
    from app.services.snow_sync import _resolve_timezone

    assert _resolve_timezone("Mars/Olympus_Mons") is not None
    assert _resolve_timezone("") is not None
    assert _resolve_timezone(None) is not None


def test_resolve_timezone_honours_the_schedule_zone():
    from app.services.snow_sync import _resolve_timezone

    tz = _resolve_timezone("US/Central")
    offset = datetime(2027, 12, 10, 19, 0, tzinfo=tz).utcoffset()
    assert offset == timedelta(hours=-6)


@pytest.mark.asyncio
async def test_fetch_keeps_floating_spans_and_normalises_to_utc(monkeypatch, runtime_settings):
    """End-to-end over the two-request fetch: a floating span from a
    zone-less schedule is kept and stored as naive UTC."""
    from app.config import settings as cfg_settings
    from app.services import snow_sync

    runtime_settings(snow_floating_timezone="US/Central")
    monkeypatch.setattr(cfg_settings, "snow_base_url", "https://snow.example.com")
    monkeypatch.setattr(cfg_settings, "snow_api_username", "u")
    monkeypatch.setattr(cfg_settings, "snow_api_password", "p")

    async def fake_fetch_json(client, path, params):
        if "blackout" in path:
            # No time_zone set - exactly like the real floating schedules.
            return [{"sys_id": "sched-1", "name": "DC Rally Freeze Prod and Cert", "time_zone": ""}]
        return [
            {
                "sys_id": "span-1",
                "schedule": {"value": "sched-1"},
                "name": "December DC Rally Infrastructure Weekend",
                "start_date_time": "20271210T190000",
                "end_date_time": "20271213T055959",
            }
        ]

    monkeypatch.setattr(snow_sync, "_fetch_json", fake_fetch_json)
    windows = await snow_sync.fetch_freeze_windows()

    assert len(windows) == 2, "prod + cert from one span"
    w = windows[0]
    assert w["start_at"].tzinfo is None, "stored naive"
    # Fri 19:00 CST -> 01:00 UTC Saturday.
    assert w["start_at"] == datetime(2027, 12, 11, 1, 0)
    assert w["end_at"] == datetime(2027, 12, 13, 11, 59, 59)


@pytest.mark.asyncio
async def test_fetch_skips_inverted_span(monkeypatch, runtime_settings):
    """end before start would paint the calendar unpredictably."""
    from app.config import settings as cfg_settings
    from app.services import snow_sync

    monkeypatch.setattr(cfg_settings, "snow_base_url", "https://snow.example.com")
    monkeypatch.setattr(cfg_settings, "snow_api_username", "u")
    monkeypatch.setattr(cfg_settings, "snow_api_password", "p")

    async def fake_fetch_json(client, path, params):
        if "blackout" in path:
            return [{"sys_id": "s", "name": "prod freeze", "time_zone": "UTC"}]
        return [
            {
                "sys_id": "span-bad",
                "schedule": {"value": "s"},
                "name": "backwards",
                "start_date_time": "20261210T190000Z",
                "end_date_time": "20261209T190000Z",
            }
        ]

    monkeypatch.setattr(snow_sync, "_fetch_json", fake_fetch_json)
    assert await snow_sync.fetch_freeze_windows() == []


@pytest.mark.asyncio
async def test_empty_sync_does_not_wipe_existing_windows(
    client: AsyncClient, admin_token: str, monkeypatch, runtime_settings
):
    """A misconfigured filter must not blank a populated freeze calendar.

    Replacing real windows with nothing while still reporting success would
    show the operator a clean board and let them schedule into a live freeze.
    """
    from app import config as config_module
    from app.services import snow_sync

    runtime_settings(snow_sync_enabled=True)
    monkeypatch.setattr(config_module.settings, "snow_base_url", "https://snow.example.com")
    monkeypatch.setattr(config_module.settings, "snow_api_username", "u")
    monkeypatch.setattr(config_module.settings, "snow_api_password", "p")
    headers = {"Authorization": f"Bearer {admin_token}"}

    async def populated():
        return [
            {
                "schedule_sys_id": "s1",
                "span_sys_id": "sp1",
                "name": "Sabre PROD Environment Holiday Freeze",
                "environment": "prod",
                "start_at": datetime(2026, 12, 18, 6, 1),
                "end_at": datetime(2027, 1, 5, 0, 59),
            }
        ]

    monkeypatch.setattr(snow_sync, "fetch_freeze_windows", populated)
    first = (await client.post("/api/freezes/sync", headers=headers)).json()
    assert first["success"] is True and first["windows_count"] == 1

    async def empty():
        return []

    monkeypatch.setattr(snow_sync, "fetch_freeze_windows", empty)
    second = (await client.post("/api/freezes/sync", headers=headers)).json()
    assert second["success"] is False, "an empty result must be flagged, not silently accepted"
    assert "kept the previous" in second["message"]

    # The real proof: the window is still queryable.
    listed = (
        await client.get("/api/freezes?start=2026-12-01T00:00:00&end=2027-02-01T00:00:00", headers=headers)
    ).json()
    assert len(listed) == 1, "existing freeze windows must survive an empty sync"


@pytest.mark.asyncio
async def test_empty_sync_is_fine_when_nothing_stored_yet(
    client: AsyncClient, admin_token: str, monkeypatch, runtime_settings
):
    """The guard must not block a legitimately empty first sync."""
    from app import config as config_module
    from app.services import snow_sync

    runtime_settings(snow_sync_enabled=True)
    monkeypatch.setattr(config_module.settings, "snow_base_url", "https://snow.example.com")
    monkeypatch.setattr(config_module.settings, "snow_api_username", "u")
    monkeypatch.setattr(config_module.settings, "snow_api_password", "p")

    async def empty():
        return []

    monkeypatch.setattr(snow_sync, "fetch_freeze_windows", empty)
    body = (await client.post("/api/freezes/sync", headers={"Authorization": f"Bearer {admin_token}"})).json()
    assert body["success"] is True
    assert body["windows_count"] == 0
