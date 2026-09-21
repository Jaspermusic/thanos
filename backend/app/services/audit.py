from __future__ import annotations

import json

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog

logger = structlog.get_logger()


def _json_safe(detail: dict | None) -> dict:
    """Round-trip through json.dumps(default=str) so date/datetime/Decimal/etc.
    values in audit detail payloads never blow up the JSON column write - the
    audit log is best-effort bookkeeping, not the mutation itself, so it must
    never be able to fail (and roll back) the request that triggered it."""
    if not detail:
        return {}
    return json.loads(json.dumps(detail, default=str))


async def record(
    db: AsyncSession, actor: str, action: str, target: str = "", detail: dict | None = None, ip: str = ""
) -> None:
    """Best-effort audit trail write. The calling mutation (task update,
    script run, ...) has already been committed by this point in every call
    site - a failure here must never surface as a 500 to the user or make a
    successful action look like it failed, so any error is logged and
    swallowed rather than re-raised."""
    try:
        entry = AuditLog(actor=actor, action=action, target=target, detail=_json_safe(detail), ip=ip)
        db.add(entry)
        await db.commit()
    except Exception:  # noqa: BLE001 - audit logging must never break the caller
        await db.rollback()
        logger.warning("audit.record_failed", action=action, actor=actor, target=target, exc_info=True)
