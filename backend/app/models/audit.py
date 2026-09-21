from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class AuditLog(Base):
    """Every meaningful mutation in the system, for stability & compliance:
    who did what, when. Never deleted, never edited.
    """

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Indexed: the audit list/filter queries always order by timestamp desc
    # and non-admins filter by actor/target (see routers/audit.py) - without
    # these, every audit page load does a full table scan that only gets
    # slower as the log grows (it's the fastest-growing table in the app).
    timestamp: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)
    actor: Mapped[str] = mapped_column(String(128), index=True)
    action: Mapped[str] = mapped_column(String(64))  # e.g. task.create, script.run, task.status_update
    target: Mapped[str] = mapped_column(String(255), default="", index=True)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    ip: Mapped[str] = mapped_column(String(64), default="")
