from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

TODO_FOLDER_STATES = ["active", "completed", "archived"]


class TodoFolder(Base):
    __tablename__ = "todo_folders"

    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("todo_folders.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    """Owner of this folder (and, transitively, everything inside it) - each
    person's To-Do workspace is private. Nullable only so legacy rows from
    before this field existed can be migrated (backfilled to the admin
    user) rather than orphaned - see database.py's todo/notes ownership
    migration."""
    name: Mapped[str] = mapped_column(String(255))
    color: Mapped[str] = mapped_column(String(32), default="")
    state: Mapped[str] = mapped_column(String(32), default="active")
    is_system: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    """Marks a folder Thanos manages on the user's behalf rather than one
    they created and curate.

    There is exactly one today: the inbox backing the Tasks tab. Tasks
    added there belong to no list conceptually, but `TodoItem.folder_id`
    is NOT NULL, so they need somewhere to live. Flagging that folder
    keeps it out of the sidebar instead of littering the list pane with a
    folder the user never asked for.

    Deliberately a flag rather than a new `state` value: `state` is the
    user-facing active/completed/archived lifecycle they move lists
    through by hand, and a system folder is orthogonal to that - it is
    hidden regardless of which state it is in."""
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))

    parent: Mapped["TodoFolder | None"] = relationship(
        back_populates="children",
        remote_side=lambda: [TodoFolder.id],
    )
    children: Mapped[list["TodoFolder"]] = relationship(
        back_populates="parent",
        cascade="all, delete-orphan",
        order_by=lambda: (TodoFolder.position, TodoFolder.id),
    )
    items: Mapped[list["TodoItem"]] = relationship(back_populates="folder", cascade="all, delete-orphan")


class TodoItem(Base):
    __tablename__ = "todo_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    folder_id: Mapped[int] = mapped_column(ForeignKey("todo_folders.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(255))
    notes: Mapped[str] = mapped_column(Text, default="")
    deadline: Mapped[date | None] = mapped_column(Date, nullable=True)
    done: Mapped[bool] = mapped_column(Boolean, default=False)
    is_favorite: Mapped[bool] = mapped_column(Boolean, default=False)
    position: Mapped[int] = mapped_column(Integer, default=0)
    """Rank inside the owning list. Scoped per folder, so two items in
    different lists routinely share a position."""
    my_day_position: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    """Rank inside the cross-list My Day view.

    Kept separate from `position` on purpose: My Day gathers tasks from
    many lists, so ranking it through the per-list `position` would
    reshuffle every source list as a side effect of prioritising a day.
    Ties (everything is 0 until first dragged) fall back to deadline/id,
    so the view is deterministic before anyone drags anything."""
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    folder: Mapped[TodoFolder] = relationship(back_populates="items")
