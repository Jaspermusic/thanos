"""Daily sync of the ServiceNow change-freeze / blackout calendar into
Thanos's local DB, so the release calendar can render freeze windows
instantly and warn operators before they schedule a CR into one.

Source tables (ServiceNow REST Table API):
  - cmn_schedule_blackout : one row per named freeze/blackout schedule
  - cmn_schedule_span     : one row per concrete date/time range under a
                            schedule (a schedule can repeat/have many spans)

Only schedules whose name mentions "prod" or "cert" are kept (per SRE
requirement - dev/qa freezes and internal SNOW-only maintenance are noise).
Canceled schedules (name prefixed "CANCELED") are dropped entirely.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import structlog
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import features
from app.config import settings
from app.models.freeze import FreezeSyncStatus, FreezeWindow
from app.services import app_settings

log = structlog.get_logger()

_SPAN_DT_FORMAT = "%Y%m%dT%H%M%SZ"
_SPAN_DT_FORMAT_FLOATING = "%Y%m%dT%H%M%S"


def _classify_environments(name: str) -> list[str]:
    """A schedule name can mention several environments at once (e.g. the
    DST freeze 'Sabre Cert/Prod Environment Freeze') - return every
    environment tag that applies so the caller can materialize one row per
    environment.

    Both the environment keywords and the "this schedule was cancelled"
    markers come from runtime settings, so an install whose ServiceNow
    names its environments differently (staging/uat/live...) can be
    retargeted from the Settings page instead of by patching this
    function."""
    cfg = app_settings.current()
    lowered = name.lower()
    if any(marker in lowered for marker in cfg.freeze_cancelled_keywords):
        return []
    return [env for env in cfg.freeze_environments if env in lowered]


def _resolve_timezone(name: str | None) -> ZoneInfo:
    """Best-effort IANA lookup with a UTC fallback.

    A schedule can carry a timezone ServiceNow knows but the host tzdata does
    not. Falling back to UTC keeps the window - shifted at worst - which beats
    dropping a production freeze off the calendar entirely.
    """
    for candidate in (name, app_settings.current().snow_floating_timezone):
        if not candidate:
            continue
        try:
            return ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError):
            log.warning("snow_sync.unknown_timezone", timezone=candidate)
    return timezone.utc


def _parse_span_datetime(value: str | None, tz: tzinfo | None = None) -> datetime | None:
    """Parse one ServiceNow schedule-span timestamp into an aware datetime.

    ServiceNow emits two shapes from cmn_schedule_span, and the difference is
    meaningful rather than cosmetic:

      "20261017T110000Z"  - absolute UTC.
      "20261017T110000"   - a *floating* local time, to be read in the parent
                            schedule's timezone.

    Only the first was accepted before, so every floating span was silently
    skipped - roughly a third of this instance's windows, including several
    enterprise production freezes, never reached the calendar at all.
    """
    if not value:
        return None
    try:
        return datetime.strptime(value, _SPAN_DT_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    try:
        naive = datetime.strptime(value, _SPAN_DT_FORMAT_FLOATING)
    except ValueError:
        return None
    return naive.replace(tzinfo=tz or timezone.utc)


# ServiceNow is a shared, frequently-busy system: a single 502 or a reset
# connection at 04:00 UTC should not cost the calendar a whole day of
# freeze data. Retries are attempted only for failures that are plausibly
# transient - a 401 (bad credentials) fails immediately, because retrying
# it just risks locking the service account out.
_RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


async def _fetch_json(client: httpx.AsyncClient, path: str, params: dict) -> list[dict]:
    cfg = app_settings.current()
    max_attempts = cfg.snow_max_attempts
    base_delay = cfg.snow_retry_base_delay_seconds

    last_error: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            resp = await client.get(path, params=params)
            resp.raise_for_status()
            payload = resp.json()
            # A proxy or SSO login page can return 200 with HTML or a non-dict
            # body; treating that as "no windows" would silently wipe the
            # freeze calendar, so make it a hard error instead.
            if not isinstance(payload, dict):
                raise ValueError(f"ServiceNow returned a non-JSON-object response for {path}")
            result = payload.get("result", [])
            return result if isinstance(result, list) else []
        except httpx.HTTPStatusError as exc:
            last_error = exc
            if exc.response.status_code not in _RETRYABLE_STATUS:
                raise
        except (httpx.TransportError, ValueError) as exc:
            last_error = exc

        if attempt < max_attempts:
            delay = base_delay * (2 ** (attempt - 1))
            log.warning("snow_sync.retry", path=path, attempt=attempt, delay_s=delay, error=str(last_error))
            await asyncio.sleep(delay)

    raise last_error if last_error else RuntimeError(f"ServiceNow request to {path} failed")


async def fetch_freeze_windows() -> list[dict]:
    """Hit the ServiceNow REST API and return a flat list of freeze-window
    dicts ready to persist. Raises on auth/network failure - caller decides
    how to record that in FreezeSyncStatus."""

    cfg = app_settings.current()
    auth = (settings.snow_api_username, settings.snow_api_password)

    async with httpx.AsyncClient(
        base_url=settings.snow_base_url.strip(), auth=auth, timeout=cfg.snow_sync_timeout_seconds
    ) as client:
        schedules = await _fetch_json(
            client,
            "/api/now/table/cmn_schedule_blackout",
            {"sysparm_limit": cfg.snow_schedules_limit, "sysparm_fields": "sys_id,name,time_zone"},
        )
        if len(schedules) >= cfg.snow_schedules_limit:
            # Silent truncation would drop freezes with no visible symptom.
            log.warning("snow_sync.schedules_truncated", returned=len(schedules), limit=cfg.snow_schedules_limit)

        # sys_id -> list of environments this schedule applies to (may be
        # empty if it's neither prod nor cert, or is canceled -> skip it).
        schedule_envs: dict[str, list[str]] = {}
        # sys_id -> timezone used to read that schedule's floating span times.
        schedule_tz: dict[str, tzinfo] = {}
        for sched in schedules:
            envs = _classify_environments(sched.get("name", ""))
            if envs:
                schedule_envs[sched["sys_id"]] = envs
                schedule_tz[sched["sys_id"]] = _resolve_timezone(sched.get("time_zone"))

        if not schedule_envs:
            return []

        ids_csv = ",".join(schedule_envs.keys())
        spans = await _fetch_json(
            client,
            "/api/now/table/cmn_schedule_span",
            {
                "sysparm_query": f"scheduleIN{ids_csv}",
                "sysparm_limit": cfg.snow_spans_limit,
                "sysparm_fields": "sys_id,schedule,name,start_date_time,end_date_time",
            },
        )
        if len(spans) >= cfg.snow_spans_limit:
            log.warning("snow_sync.spans_truncated", returned=len(spans), limit=cfg.snow_spans_limit)

    windows: list[dict] = []
    skipped = 0
    for span in spans:
        schedule_ref = span.get("schedule")
        schedule_id = schedule_ref.get("value") if isinstance(schedule_ref, dict) else schedule_ref
        envs = schedule_envs.get(schedule_id)
        if not envs:
            continue
        tz = schedule_tz.get(schedule_id)
        start_at = _parse_span_datetime(span.get("start_date_time"), tz)
        end_at = _parse_span_datetime(span.get("end_date_time"), tz)
        if start_at is None or end_at is None:
            # Loud, because an unparseable span silently removes a freeze
            # window from the calendar - the exact failure that hid ~30% of
            # this instance's windows for months.
            skipped += 1
            log.warning(
                "snow_sync.span_unparseable",
                span_sys_id=span.get("sys_id"),
                name=span.get("name"),
                start_date_time=span.get("start_date_time"),
                end_date_time=span.get("end_date_time"),
            )
            continue
        if end_at < start_at:
            skipped += 1
            log.warning("snow_sync.span_inverted", span_sys_id=span.get("sys_id"), name=span.get("name"))
            continue
        name = span.get("name") or ""
        for env in envs:
            windows.append(
                {
                    "schedule_sys_id": schedule_id,
                    "span_sys_id": span["sys_id"],
                    "name": name,
                    "environment": env,
                    # Stored as naive UTC; both shapes are normalised above.
                    "start_at": start_at.astimezone(timezone.utc).replace(tzinfo=None),
                    "end_at": end_at.astimezone(timezone.utc).replace(tzinfo=None),
                }
            )
    if skipped:
        log.warning("snow_sync.spans_skipped", skipped=skipped, kept=len(windows))
    return windows


async def sync_freeze_calendar(db: AsyncSession) -> FreezeSyncStatus:
    """Pull the latest freeze calendar from SNOW and replace the local
    mirror. Idempotent - safe to run manually or on the daily cron."""

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    status_row = await db.get(FreezeSyncStatus, 1)
    if status_row is None:
        status_row = FreezeSyncStatus(id=1)
        db.add(status_row)

    if not features.is_enabled(features.Feature.freezes):
        status_row.last_run_at = now
        status_row.success = False
        status_row.message = "Freezes feature is turned off in Settings"
        await db.commit()
        return status_row

    if not app_settings.current().snow_sync_enabled:
        status_row.last_run_at = now
        status_row.success = False
        status_row.message = "ServiceNow sync is turned off in Settings"
        await db.commit()
        return status_row

    if not settings.snow_api_username or not settings.snow_api_password:
        status_row.last_run_at = now
        status_row.success = False
        status_row.message = "Missing SNOW_API_USERNAME/SNOW_API_PASSWORD"
        await db.commit()
        log.warning("freeze_sync.skipped", reason=status_row.message)
        return status_row

    # Checked separately from the credentials because a blank or scheme-less
    # base URL fails deep inside httpx as "Request URL is missing an
    # 'http://' or 'https://' protocol" - an error that points at the HTTP
    # client rather than at the one setting that actually needs fixing.
    snow_base_url = settings.snow_base_url.strip()
    if not snow_base_url:
        status_row.last_run_at = now
        status_row.success = False
        status_row.message = "Missing THANOS_SNOW_BASE_URL (e.g. https://yourcompany.service-now.com)"
        await db.commit()
        log.warning("freeze_sync.skipped", reason=status_row.message)
        return status_row

    if not snow_base_url.startswith(("http://", "https://")):
        status_row.last_run_at = now
        status_row.success = False
        status_row.message = f"THANOS_SNOW_BASE_URL must start with http:// or https:// (got {snow_base_url!r})"
        await db.commit()
        log.warning("freeze_sync.skipped", reason=status_row.message)
        return status_row

    try:
        windows = await fetch_freeze_windows()
    except Exception as exc:
        # Deliberately broad. The one guarantee this function owes its
        # callers is that the status row always reflects what actually
        # happened - a sync that failed must never leave yesterday's
        # "success" on screen, because the operator reads that row to
        # decide whether the freeze calendar can be trusted.
        #
        # Catching only httpx.HTTPError used to miss the ValueError raised
        # above for a non-JSON body, which is exactly what ServiceNow
        # returns when the service account's SSO session has expired and it
        # serves a login page with HTTP 200. That escaped uncaught through
        # the scheduled job, so the nightly sync silently stopped working
        # while the UI kept reporting the previous day's success.
        status_row.last_run_at = now
        status_row.success = False
        status_row.message = f"SNOW request failed: {exc}"
        await db.commit()
        log.error("freeze_sync.failed", error=str(exc), error_type=type(exc).__name__)
        return status_row

    # Replace-all: SNOW is authoritative and the dataset is small (a few
    # hundred rows), so a full refresh is simpler and safer than diffing.
    #
    # One exception: refuse to replace a populated calendar with nothing.
    # An empty result is far more often a misconfiguration (freeze_environments
    # edited to something that matches no schedule name, or SNOW returning a
    # filtered/empty payload) than a genuine "there are no freezes anymore".
    # Wiping on that would blank the calendar while still reporting success -
    # the operator would see a clean board and schedule straight into a live
    # freeze. Keep the previous data and flag it for a human instead.
    if not windows:
        existing = await db.scalar(select(func.count()).select_from(FreezeWindow))
        if existing:
            status_row.last_run_at = now
            status_row.success = False
            status_row.message = (
                f"ServiceNow returned no freeze windows; kept the previous {existing}. "
                "Check the freeze environment keywords in Settings."
            )
            await db.commit()
            log.error("freeze_sync.empty_result_kept_existing", existing=existing)
            return status_row

    await db.execute(delete(FreezeWindow))
    for w in windows:
        db.add(FreezeWindow(**w, source="servicenow", synced_at=now))

    status_row.last_run_at = now
    status_row.last_success_at = now
    status_row.success = True
    status_row.windows_count = len(windows)
    status_row.message = (
        f"Synced {len(windows)} freeze windows ({', '.join(app_settings.current().freeze_environments)})"
    )
    await db.commit()
    log.info("freeze_sync.success", windows_count=len(windows))
    return status_row


async def list_freeze_windows(db: AsyncSession, start, end) -> list[FreezeWindow]:
    result = await db.execute(
        select(FreezeWindow)
        .where(FreezeWindow.end_at >= start, FreezeWindow.start_at <= end)
        .order_by(FreezeWindow.start_at)
    )
    return list(result.scalars().all())
