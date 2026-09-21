from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class Note(Base):
    """A quick, freeform note - personal by default, or shared with one
    team (see `team_id`).

    Written in a plain-text style (headings, checklists, bullet lists),
    optionally with one spreadsheet-style table attached. Tags are stored
    as a simple comma-separated string rather than a separate table since
    notes are lightweight and don't need relational tag management."""

    __tablename__ = "notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    """Who created this note. For a personal note (`team_id IS NULL`) this
    is also the only person who can see it. For a team note it stays the
    original author - used to decide who may un-share or delete it, and
    shown in the UI so people know whose note they're editing. Nullable
    only for legacy rows pre-dating this field (backfilled to the admin
    user during migration)."""
    team_id: Mapped[int | None] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=True, index=True, default=None
    )
    """Which team this note is shared with, or NULL for a private personal
    note. This single nullable column is the whole personal/team split:
    NULL means "mine alone", set means "any editor of that team may read
    and write it". Deliberately reuses the existing team-editor permission
    (`security.can_edit_team`) rather than inventing a second sharing
    model, so revoking someone's team edit access also revokes their
    access to that team's notes - there is only one place to manage it.

    Team *viewers* are intentionally excluded: every user is a viewer of
    every team by default, so including them would mean everyone sees
    every team's notes, which is exactly the "all teams" chaos the team
    scoping was introduced to avoid.

    ON DELETE CASCADE: if a team is deleted its shared notes go with it,
    matching how the team's calendar data behaves."""
    title: Mapped[str] = mapped_column(String(255), default="Untitled")
    content: Mapped[str] = mapped_column(Text, default="")
    tags: Mapped[str] = mapped_column(Text, default="")
    is_pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    position: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    """Manual sort rank within the note's list section, set by dragging.

    Notes are listed by `is_pinned DESC, position ASC, updated_at DESC`.
    Every note starts at 0, so until something is actually dragged the
    ordering collapses to the original "pinned first, most recently
    edited first" behaviour. Once a section is reordered its notes get
    0..n-1 and the manual order wins; `updated_at` remains the tiebreak,
    which is what floats a brand-new note (position 0) to the top of its
    group.

    Numbering is per rendered section (personal/team, pinned/unpinned)
    rather than global. Those groups are separated by the `is_pinned` and
    `team_id` sort/filter before `position` is consulted, so reusing the
    same small integers across them cannot interleave them."""
    table_data: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    """Optional spreadsheet-style table attached to this note, stored as
    `{"columns": [{"id", "label", "width"}], "rows": [{"id", "height",
    "cells": {column_id: text}}]}`.

    Deliberately nullable rather than defaulting to an empty table: NULL
    means "this note has no table" (the overwhelmingly common case, and
    what every pre-existing note is after this column was added), so the
    UI can show the plain notepad alone until the user explicitly adds
    one. Kept as a JSON blob rather than real relational rows/columns
    tables because a note's table is free-form scratch space owned
    entirely by one person - it's never queried, joined, or aggregated
    across notes, so normalizing it would add migration surface and
    per-cell write amplification for no benefit."""
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
