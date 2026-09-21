from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.features import Feature
from app.models.recurring import RecurringTask
from app.models.task import AppEntity
from app.models.team import Team, TeamMembership
from app.models.user import User
from app.schemas.team import (
    TeamCreate,
    TeamMemberCreate,
    TeamMemberOut,
    TeamMemberUpdate,
    TeamOut,
    TeamUpdate,
)
from app.security import Role, get_current_user, require_feature, require_role, role_of
from app.seed import ensure_admin_team_memberships, ensure_default_viewer_memberships
from app.services import audit

# The entire teams resource is meaningless in local mode: there is one
# implicit workspace, so creating/managing teams is pure friction. Gate the
# whole router rather than each endpoint individually.
router = APIRouter(
    prefix="/api/teams",
    tags=["teams"],
    dependencies=[Depends(require_feature(Feature.teams))],
)

# A small, readable, high-contrast palette teams are auto-assigned from (in
# order) so every team still gets a distinguishable color dot in the admin
# UI without asking the creator to pick one - matches the calendar's
# existing environment-tag palette style.
_COLOR_PALETTE = [
    "#4d8bab",
    "#4f9e7a",
    "#c9973f",
    "#8b7bc4",
    "#8f6bb0",
    "#b25560",
    "#bd7a45",
    "#5a9bd4",
    "#6bb08f",
    "#c46b8f",
]


def _slugify_team_key(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "team"


async def _unique_team_key(db: AsyncSession, base_key: str) -> str:
    key = base_key
    suffix = 2
    while await db.scalar(select(Team.id).where(Team.key == key)) is not None:
        key = f"{base_key}-{suffix}"
        suffix += 1
    return key


async def _get_team_or_404(db: AsyncSession, team_id: int) -> Team:
    team = await db.get(Team, team_id)
    if team is None:
        raise HTTPException(status_code=404, detail="Team not found")
    return team


async def _member_counts(db: AsyncSession) -> dict[int, int]:
    result = await db.execute(
        select(TeamMembership.team_id, func.count(TeamMembership.id)).group_by(TeamMembership.team_id)
    )
    return dict(result.all())


async def _user_team_roles(db: AsyncSession, user: User) -> dict[int, str]:
    result = await db.execute(
        select(TeamMembership.team_id, TeamMembership.role).where(TeamMembership.user_id == user.id)
    )
    return dict(result.all())


async def _to_out(
    db: AsyncSession,
    team: Team,
    user: User,
    member_counts: dict[int, int] | None = None,
    user_roles: dict[int, str] | None = None,
) -> TeamOut:
    counts = member_counts if member_counts is not None else await _member_counts(db)
    roles = user_roles if user_roles is not None else await _user_team_roles(db, user)
    my_role = roles.get(team.id)
    is_admin = role_of(user) == Role.admin
    return TeamOut(
        id=team.id,
        key=team.key,
        name=team.name,
        description=team.description,
        color=team.color,
        created_at=team.created_at,
        member_count=counts.get(team.id, 0),
        my_role=my_role,
        can_edit=is_admin or my_role == "editor",
    )


@router.get("", response_model=list[TeamOut])
async def list_teams(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Open to any authenticated user - the Calendar/Release-Trains team
    dropdown needs to list every team so people can view each other's work,
    even ones they aren't a member of."""
    result = await db.execute(select(Team).order_by(Team.name))
    teams = result.scalars().all()
    counts = await _member_counts(db)
    roles = await _user_team_roles(db, user)
    return [await _to_out(db, team, user, counts, roles) for team in teams]


@router.post("", response_model=TeamOut, status_code=201)
async def create_team(
    payload: TeamCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role(Role.admin)),
):
    duplicate_name = await db.scalar(select(Team.id).where(func.lower(Team.name) == payload.name.strip().lower()))
    if duplicate_name is not None:
        raise HTTPException(status_code=409, detail="A team with this name already exists")

    base_key = _slugify_team_key(payload.key or payload.name)
    key = await _unique_team_key(db, base_key)
    team_count = await db.scalar(select(func.count(Team.id))) or 0
    color = _COLOR_PALETTE[team_count % len(_COLOR_PALETTE)]

    team = Team(key=key, name=payload.name.strip(), description=payload.description, color=color)
    db.add(team)
    await db.commit()
    await db.refresh(team)
    # Every existing user can immediately view this new team's calendar
    # (viewer by default); admins additionally get editor rights.
    await ensure_admin_team_memberships(db)
    await ensure_default_viewer_memberships(db)
    await audit.record(db, actor=user.username, action="team.create", target=team.key)
    return await _to_out(db, team, user)


@router.patch("/{team_id}", response_model=TeamOut)
async def update_team(
    team_id: int,
    payload: TeamUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role(Role.admin)),
):
    team = await _get_team_or_404(db, team_id)
    changes = payload.model_dump(exclude_unset=True)
    if "name" in changes and changes["name"] is not None:
        normalized_name = changes["name"].strip()
        if not normalized_name:
            raise HTTPException(status_code=400, detail="Team name is required")
        duplicate_name = await db.scalar(
            select(Team.id).where(func.lower(Team.name) == normalized_name.lower(), Team.id != team.id)
        )
        if duplicate_name is not None:
            raise HTTPException(status_code=409, detail="A team with this name already exists")
        changes["name"] = normalized_name
    for field, value in changes.items():
        setattr(team, field, value)
    await db.commit()
    await db.refresh(team)
    await audit.record(db, actor=user.username, action="team.update", target=team.key, detail=changes)
    return await _to_out(db, team, user)


@router.delete("/{team_id}", status_code=204)
async def delete_team(
    team_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role(Role.admin)),
):
    """Refuses to delete a team that still owns tasks/recurring trains -
    reassign or delete those first. This avoids silently orphaning calendar
    data or leaving it stuck in the site-admin-only edit state that a null
    `team_id` implies (see `security.can_edit_team`)."""
    team = await _get_team_or_404(db, team_id)
    app_count = await db.scalar(select(func.count(AppEntity.id)).where(AppEntity.team_id == team_id))
    train_count = await db.scalar(select(func.count(RecurringTask.id)).where(RecurringTask.team_id == team_id))
    if app_count or train_count:
        raise HTTPException(
            status_code=409,
            detail="This team still owns tasks or release trains - reassign or delete those first",
        )
    await db.delete(team)
    await db.commit()
    await audit.record(db, actor=user.username, action="team.delete", target=team.key)


@router.get("/{team_id}/members", response_model=list[TeamMemberOut])
async def list_members(
    team_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    del user
    await _get_team_or_404(db, team_id)
    result = await db.execute(
        select(TeamMembership, User.username)
        .join(User, User.id == TeamMembership.user_id)
        .where(TeamMembership.team_id == team_id)
        .order_by(User.username)
    )
    return [
        TeamMemberOut(
            id=membership.id,
            team_id=membership.team_id,
            user_id=membership.user_id,
            username=username,
            role=membership.role,
            created_at=membership.created_at,
        )
        for membership, username in result.all()
    ]


@router.post("/{team_id}/members", response_model=TeamMemberOut, status_code=201)
async def add_member(
    team_id: int,
    payload: TeamMemberCreate,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_role(Role.admin)),
):
    await _get_team_or_404(db, team_id)
    target_user = await db.get(User, payload.user_id)
    if target_user is None:
        raise HTTPException(status_code=404, detail="User not found")
    existing = await db.scalar(
        select(TeamMembership).where(TeamMembership.team_id == team_id, TeamMembership.user_id == payload.user_id)
    )
    if existing is not None:
        raise HTTPException(status_code=409, detail=f"{target_user.username} is already a member of this team")
    membership = TeamMembership(team_id=team_id, user_id=payload.user_id, role=payload.role)
    db.add(membership)
    await db.commit()
    await db.refresh(membership)
    await audit.record(
        db,
        actor=admin.username,
        action="team.member_add",
        target=f"{team_id}/{target_user.username}",
        detail={"role": payload.role},
    )
    return TeamMemberOut(
        id=membership.id,
        team_id=membership.team_id,
        user_id=membership.user_id,
        username=target_user.username,
        role=membership.role,
        created_at=membership.created_at,
    )


@router.patch("/{team_id}/members/{member_id}", response_model=TeamMemberOut)
async def update_member(
    team_id: int,
    member_id: int,
    payload: TeamMemberUpdate,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_role(Role.admin)),
):
    membership = await db.get(TeamMembership, member_id)
    if membership is None or membership.team_id != team_id:
        raise HTTPException(status_code=404, detail="Membership not found")
    membership.role = payload.role
    await db.commit()
    await db.refresh(membership)
    target_user = await db.get(User, membership.user_id)
    await audit.record(
        db,
        actor=admin.username,
        action="team.member_update",
        target=f"{team_id}/{membership.user_id}",
        detail={"role": payload.role},
    )
    return TeamMemberOut(
        id=membership.id,
        team_id=membership.team_id,
        user_id=membership.user_id,
        username=target_user.username if target_user else "",
        role=membership.role,
        created_at=membership.created_at,
    )


@router.delete("/{team_id}/members/{member_id}", status_code=204)
async def remove_member(
    team_id: int,
    member_id: int,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_role(Role.admin)),
):
    membership = await db.get(TeamMembership, member_id)
    if membership is None or membership.team_id != team_id:
        raise HTTPException(status_code=404, detail="Membership not found")
    await db.delete(membership)
    await db.commit()
    await audit.record(db, actor=admin.username, action="team.member_remove", target=f"{team_id}/{membership.user_id}")
