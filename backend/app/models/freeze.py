from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class FreezeWindow(Base):
    """A change-freeze/blackout window synced daily from ServiceNow
    (cmn_schedule_blackout + cmn_schedule_span). Read-only from Thanos's
    perspective - SNOW is the source of truth, we just mirror it locally so
    the calendar can render it instantly without a live round-trip.
    """

    __tablename__ = "freeze_windows"
    __table_args__ = (UniqueConstraint("span_sys_id", "environment", name="uq_freeze_span_env"),)

    id: Mapped[int] = mapped_column(primary_key=True)

    schedule_sys_id: Mapped[str] = mapped_column(String(64), index=True)
    span_sys_id: Mapped[str] = mapped_column(String(64), index=True)

    name: Mapped[str] = mapped_column(String(255))
    environment: Mapped[str] = mapped_column(String(16))
    """Which environment this window applies to. The set of recognised
    values is configurable at runtime (`freeze_environments` in the global
    settings); it defaults to prod/cert."""

    start_at: Mapped[datetime] = mapped_column(DateTime)  # stored as UTC (naive)
    end_at: Mapped[datetime] = mapped_column(DateTime)  # stored as UTC (naive)

    source: Mapped[str] = mapped_column(String(32), default="servicenow")
    synced_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))


class FreezeSyncStatus(Base):
    """Singleton row (id=1) tracking the health of the last SNOW sync run,
    surfaced in the UI so operators know how fresh the freeze data is."""

    __tablename__ = "freeze_sync_status"

    id: Mapped[int] = mapped_column(primary_key=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    success: Mapped[bool] = mapped_column(Boolean, default=False)
    windows_count: Mapped[int] = mapped_column(default=0)
    message: Mapped[str] = mapped_column(String(512), default="")
