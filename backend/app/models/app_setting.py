"""Persisted global runtime settings - the database side of
`app/schemas/app_settings.py`.

Stored as a single JSON blob on one singleton row, for the same reasons
`user_preferences` does it: these values are only ever read and written
wholesale, never filtered or aggregated, so a column per setting would buy
nothing and cost a schema migration every time a new knob is added. The API
layer validates the blob against a strict Pydantic model, so malformed or
unknown keys can never accumulate here.

The row deliberately stores only *explicitly set* keys rather than a full
snapshot of every field. That way a setting left alone keeps tracking its
default - including defaults that are seeded from `.env` - instead of being
frozen at whatever the default happened to be on the day the row was first
written.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

SINGLETON_ID = 1


class AppSetting(Base):
    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(primary_key=True, default=SINGLETON_ID)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
    updated_by: Mapped[str] = mapped_column(String(150), default="")
