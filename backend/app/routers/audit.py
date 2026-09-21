from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.features import Feature
from app.models.audit import AuditLog
from app.models.user import User
from app.schemas.audit import AuditLogOut
from app.security import Role, require_feature, require_role

# The audit trail exists to attribute actions to one of several people; with
# a single account it only ever names you. Gate the whole router.
router = APIRouter(
    prefix="/api/audit",
    tags=["audit"],
    dependencies=[Depends(require_feature(Feature.audit_log))],
)


@router.get("", response_model=list[AuditLogOut])
async def list_audit(
    # Bounded on purpose: the audit table grows forever, and an unbounded
    # `?limit=` lets any operator ask the server to serialize the entire
    # history into one JSON response.
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role(Role.operator)),
):
    stmt = select(AuditLog).order_by(AuditLog.timestamp.desc(), AuditLog.id.desc()).limit(limit).offset(offset)
    if user.role != Role.admin:
        # Non-admin operators only get entries that actually concern them -
        # their own actions, or actions an admin took targeting their
        # account (password resets, deactivation, ...) - not the entire
        # system's trail (other users' logins, other teams' changes, other
        # accounts being managed, ...). Only admins need full oversight.
        stmt = stmt.where(or_(AuditLog.actor == user.username, AuditLog.target == user.username))
    result = await db.execute(stmt)
    return list(result.scalars().all())
