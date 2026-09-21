"""Persisted configuration + health of the off-site (GCS bucket) backup job.

Why this lives in the database rather than only in .env: the bucket copy is
the app's disaster-recovery story, and the person who owns disaster recovery
is the admin sitting in front of the UI - not whoever has shell access to
edit .env and restart the process. Keeping the knobs here means an admin can
repoint the bucket, change the cadence, or switch the job off entirely from
the Admin page, and the change takes effect on the next tick without a
restart.

The .env values (`THANOS_CLOUD_BACKUP_*` in config.py) still matter: they
seed this row the very first time the app boots. That ordering is what makes
"clone the repo onto a new server and pull the data back from the bucket"
work - on a brand new machine the database is empty, so there is nothing to
read the bucket URI *from* except the environment.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

SINGLETON_ID = 1


class CloudBackupState(Base):
    """Singleton row (id=1) holding both the settings and the last-run
    health of the bucket sync, mirroring the FreezeSyncStatus pattern used
    for the ServiceNow sync."""

    __tablename__ = "cloud_backup_state"

    id: Mapped[int] = mapped_column(primary_key=True, default=SINGLETON_ID)

    # --- Settings (admin-editable) ---
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # Full destination, e.g. gs://my-bucket/atsev2/thanos-data - bucket plus
    # optional prefix, stored as one string because that's how an operator
    # thinks about it (and how they'd paste it out of a gcloud storage command).
    bucket_uri: Mapped[str] = mapped_column(String(500), default="")
    interval_hours: Mapped[int] = mapped_column(Integer, default=3)
    # How many timestamped archives to keep in the bucket. The separate
    # "latest" pointer object is never pruned.
    keep: Mapped[int] = mapped_column(Integer, default=56)
    # The bucket destination this deployment has established ownership of,
    # by having successfully pushed to it or pulled from it at least once.
    # Empty means "we have never touched a bucket". Local mode refuses the
    # first push to a folder that already has objects in it unless this
    # matches, so two people who paste the same URI into their personal
    # copies cannot silently overwrite each other's backups.
    claimed_uri: Mapped[str] = mapped_column(String(500), default="")

    # --- Health of the most recent attempt (any trigger: cron or manual) ---
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")
    last_object: Mapped[str] = mapped_column(String(300), default="")
    last_size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    last_duration_ms: Mapped[int] = mapped_column(Integer, default=0)

    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc)
    )
    updated_by: Mapped[str] = mapped_column(String(150), default="")
