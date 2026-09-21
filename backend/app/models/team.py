from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.models.user import User  # noqa: F401 - referenced by the relationship() string below

TEAM_MEMBER_ROLES = ["viewer", "editor"]


class Team(Base):
    """An application/release team (e.g. 'ATSEv2', 'ISELL'). Calendar tasks
    and recurring release trains each belong to exactly one team (via
    `AppEntity.team_id` / `RecurringTask.team_id`).

    Any authenticated user may VIEW any team's calendar - that's deliberate,
    so e.g. ISELL can see what ATSEv2 has scheduled and vice versa - but
    only that team's own 'editor' members (or a site admin) may create,
    edit, delete, reschedule, or override its tasks. See
    `security.can_edit_team` for the enforcement logic and
    `routers/teams.py` for team + membership management (site-admin only).
    """

    __tablename__ = "teams"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str] = mapped_column(String(500), default="")
    color: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))

    memberships: Mapped[list["TeamMembership"]] = relationship(back_populates="team", cascade="all, delete-orphan")


class TeamMembership(Base):
    """One user's role ('viewer' | 'editor') within one team. A user can
    belong to any number of teams with a different role on each - e.g. a
    person can be an 'editor' on ATSEv2 and merely a 'viewer' on ISELL at
    the same time. This is intentionally separate from the site-wide
    `User.role` (admin/operator/viewer) in `security.py` - that axis
    controls access to global features (Users, Scripts, Audit, ...), this
    one controls per-team calendar edit rights."""

    __tablename__ = "team_memberships"
    __table_args__ = (UniqueConstraint("team_id", "user_id", name="uq_team_membership_team_user"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(16), default="viewer")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))

    team: Mapped["Team"] = relationship(back_populates="memberships")
    user: Mapped["User"] = relationship()
