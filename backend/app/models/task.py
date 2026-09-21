from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

VALID_STATUSES = ["pending", "in_progress", "blocked", "done"]


class AppEntity(Base):
    """A tracked application (e.g. payments-service)."""

    __tablename__ = "apps"
    __table_args__ = (
        # App names are only unique *within* a team, not site-wide - every
        # team gets its own independent "General"/"Adhoc" holding app for
        # one-off tasks, so a second team creating a task is never blocked
        # by the first team having already claimed that name (see
        # `_get_or_create_release` in routers/tasks.py). Legacy/unassigned
        # rows (`team_id IS NULL`) are exempt from this constraint since
        # SQLite/Postgres both treat NULL as distinct in unique indexes,
        # which is fine - they get healed into a team on first use anyway.
        UniqueConstraint("name", "team_id", name="uq_apps_name_team"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id", ondelete="SET NULL"), nullable=True, index=True)
    """Which team owns this app's one-off tasks. Nullable so legacy/
    not-yet-migrated apps still work (edit access falls back to
    site-admin-only until an admin assigns the app to a team - see
    `security.can_edit_team`)."""

    releases: Mapped[list["Release"]] = relationship(back_populates="app", cascade="all, delete-orphan")


class Release(Base):
    __tablename__ = "releases"
    # One release name per app, enforced by the database rather than only by
    # the get-or-create helper in routers/tasks.py. Two people adding the
    # first task of "R15" at the same instant both saw "no such release" and
    # both inserted one, quietly splitting that release's tasks across two
    # rows that look identical in the UI.
    __table_args__ = (UniqueConstraint("app_id", "name", name="uq_releases_app_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), index=True)
    name: Mapped[str] = mapped_column(String(128))

    app: Mapped["AppEntity"] = relationship(back_populates="releases")
    tasks: Mapped[list["Task"]] = relationship(back_populates="release", cascade="all, delete-orphan")


class Task(Base):
    """A one-off task tied to a specific app release (CR, MIT/MIG, signoff, ...)."""

    __tablename__ = "tasks"
    __table_args__ = (Index("ix_tasks_due_date_position", "due_date", "position"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    release_id: Mapped[int] = mapped_column(ForeignKey("releases.id"), index=True)

    title: Mapped[str] = mapped_column(String(255))
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    environment: Mapped[str] = mapped_column(String(64), default="prod")
    status: Mapped[str] = mapped_column(String(16), default="pending")
    is_skipped: Mapped[bool] = mapped_column(Boolean, default=False)
    """When true, the task is greyed out on the calendar and excluded from
    active/overdue nudges, but stays visible in place (unlike deleting it)."""
    owner: Mapped[str] = mapped_column(String(128), default="")
    cr_number: Mapped[str] = mapped_column(String(64), default="")
    notes: Mapped[str] = mapped_column(Text, default="")

    script_ref: Mapped[str] = mapped_column(String(128), default="")
    script_params: Mapped[dict] = mapped_column(JSON, default=dict)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc)
    )

    release: Mapped["Release"] = relationship(back_populates="tasks")
