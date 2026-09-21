from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    hashed_password: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16), default="viewer")  # admin | operator | viewer
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    sessions_valid_from: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    """Revocation watermark: any session token issued before this instant is
    refused, even though its signature and expiry are still valid (see
    `security.authenticate_token`).

    Stamped whenever an admin resets someone's password, deactivates them,
    or renames them - the situations where "log this person out everywhere,
    now" is the whole point of the action. Without it, a token leaked or
    left open on a shared machine keeps working for the rest of its
    lifetime no matter what the admin does. NULL means "never revoked",
    which is the state of every account that has never needed it."""
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
