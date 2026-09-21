from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class UserPreference(Base):
    """One row per user holding their personal UI settings (theme,
    timezone, density, landing page, default application...).

    These used to live only in the browser's localStorage, which meant a
    user who opened Thanos on a second machine - or simply in a different
    browser, or after clearing site data - silently got the factory
    defaults back and had to set everything up again. Storing them
    server-side makes a person's settings follow their *account*, which is
    what everyone assumes happens.

    The browser still keeps a localStorage copy, but purely as a
    render-blocking cache so the correct theme paints on the very first
    frame instead of flashing the default one while the API call is in
    flight. The server is the source of truth and overwrites the cache as
    soon as it answers.

    Stored as one JSON blob rather than a column per setting on purpose:
    preferences are only ever read and written wholesale for a single
    user, never filtered or aggregated across users, so a column per
    setting would buy nothing and cost a schema migration every time a new
    toggle is added to the Settings page. The API layer validates the blob
    against a strict Pydantic model, so unknown or malformed keys can never
    accumulate here.
    """

    __tablename__ = "user_preferences"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    """Also the primary key - a user has exactly one preferences row, and
    deleting the user takes it with them."""
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
