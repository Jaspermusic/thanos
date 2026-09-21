from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

TeamMemberRole = Literal["viewer", "editor"]


class TeamCreate(BaseModel):
    """`key` is optional and auto-derived from `name` (slugified, with a
    numeric suffix on collision) if omitted - the UI no longer surfaces a
    key field at all, since teams are identified by their (unique) display
    name instead. `color` is auto-assigned from a fixed palette so every
    team still gets a distinguishable dot in the Users/Teams admin UI
    without asking the creator to pick one."""

    key: str | None = Field(default=None, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    description: str = ""


class TeamUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    color: str | None = None


class TeamOut(BaseModel):
    id: int
    key: str
    name: str
    description: str
    color: str
    created_at: datetime
    member_count: int = 0
    my_role: TeamMemberRole | None = None
    """The requesting user's own membership role on this team, or null if
    they aren't a member at all (they can still view the team's calendar -
    viewing is open to everyone - they just can't edit it)."""
    can_edit: bool = False
    """Convenience flag for the frontend: true if the requesting user is
    either a site admin or an 'editor' member of this team."""

    model_config = ConfigDict(from_attributes=True)


class TeamMemberCreate(BaseModel):
    user_id: int
    role: TeamMemberRole = "viewer"


class TeamMemberUpdate(BaseModel):
    role: TeamMemberRole


class TeamMemberOut(BaseModel):
    id: int
    team_id: int
    user_id: int
    username: str
    role: TeamMemberRole
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)
