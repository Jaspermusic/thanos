"""Tests for the audit_log retention job."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app import database as db_module
from app.models.audit import AuditLog
from app.services.scheduler import purge_old_audit_logs

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# Rows are inserted through the ORM models rather than raw SQL on purpose:
# that is how production writes them, so the stored timestamp format here is
# byte-for-byte what the retention job will actually be comparing against. A
# raw INSERT binding a tz-aware datetime stores a '+00:00' suffix that no
# real row has, which would make these tests pass against a format that
# never occurs.


async def _insert_audit_rows(timestamps: list[datetime]) -> None:
    async with db_module.SessionLocal() as db:
        db.add_all(
            [
                AuditLog(timestamp=ts, actor="bot", action="test.action", target="", detail={}, ip="")
                for ts in timestamps
            ]
        )
        await db.commit()


async def _count_audit_rows() -> int:
    async with db_module.SessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(AuditLog))).scalar_one()


# ---------------------------------------------------------------------------
# audit_log retention
# ---------------------------------------------------------------------------


async def test_audit_retention_deletes_old_rows(client, admin_token, monkeypatch, runtime_settings):
    """Rows older than the configured cutoff are pruned; recent rows survive."""
    runtime_settings(audit_retention_days=30)
    now = datetime.now(timezone.utc)
    old = [now - timedelta(days=60 + i) for i in range(3)]
    recent = [now - timedelta(days=5), now]
    await _insert_audit_rows(old + recent)

    before = await _count_audit_rows()
    assert before >= 5  # at least our 5 inserted rows (plus any from login)

    await purge_old_audit_logs()

    after = await _count_audit_rows()
    # The 3 old rows should be gone; the 2 recent ones (and any login-
    # generated ones) must survive.
    assert after == before - 3


async def test_audit_retention_noop_when_nothing_old(client, admin_token, monkeypatch, runtime_settings):
    """A run with nothing past the cutoff deletes zero rows."""
    runtime_settings(audit_retention_days=365)
    now = datetime.now(timezone.utc)
    await _insert_audit_rows([now, now - timedelta(days=10)])
    before = await _count_audit_rows()

    await purge_old_audit_logs()

    assert await _count_audit_rows() == before


async def test_audit_retention_batching(client, admin_token, monkeypatch, runtime_settings):
    """Batching loop processes more rows than a single batch limit."""
    runtime_settings(audit_retention_days=1)
    monkeypatch.setattr("app.services.scheduler._RETENTION_BATCH_SIZE", 3)
    now = datetime.now(timezone.utc)
    old = [now - timedelta(days=10)] * 7
    recent = [now]
    await _insert_audit_rows(old + recent)
    before = await _count_audit_rows()

    await purge_old_audit_logs()

    after = await _count_audit_rows()
    assert after == before - 7
