"""Per-user off-site sync: where one person's data goes in a bucket.

Distinct from `models/cloud_backup.py`, which is the *deployment's* full
database backup and is admin-only. This row answers a different question:
"where does **my** data live, so I can carry it between a local copy on my
laptop and a shared server?"

Two destinations are possible and the distinction matters:

* the user pasted their own `gs://...` URI - their data goes there, and
  nobody else's Thanos can prune or overwrite it;
* they left it blank - their data goes into a per-user folder underneath
  the deployment's admin bucket. That folder is derived from the username,
  never chosen by the user, so two accounts can't collide and one person
  cannot aim their sync at somebody else's folder.

Both cases are resolved by `services/user_sync.effective_destination`,
which is the only place that decision is made.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class UserSyncState(Base):
    """One row per user: their bucket preference plus the health of their
    last push/pull. Created lazily on first use, so an account that never
    touches the feature costs nothing."""

    __tablename__ = "user_sync_state"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), unique=True, index=True)

    bucket_uri: Mapped[str] = mapped_column(String(500), default="")
    """Empty means "use the deployment's admin bucket under my own folder".
    That fallback is deliberate: the common case is a team where nobody
    wants to own a bucket, and forcing everyone to configure one would
    leave most people with no off-site copy at all."""

    shared_folder: Mapped[str] = mapped_column(String(160), default="")
    """The folder name used under the deployment's shared bucket, assigned
    once on first use and never recomputed. Without this, the folder name
    (id + a slug of the username) would shift the moment someone's
    username changed, silently splitting their archive history across two
    folders and stranding the old one where nothing looks for it again."""

    auto_push: Mapped[bool] = mapped_column(Boolean, default=False)
    """Whether the scheduled sweep includes this user. Off by default: a
    push costs a bucket write, and turning it on should be a choice."""

    last_push_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_pull_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")
    last_object: Mapped[str] = mapped_column(String(300), default="")
    last_size_bytes: Mapped[int] = mapped_column(Integer, default=0)

    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc)
    )
