"""Who may see a Runner script, and by extension its runs.

Extracted from the Runner router so that the REST endpoints and the
WebSocket log stream cannot drift apart. They did drift: the socket used
to authorize on "is this user an editor on *any* team", which is a much
weaker rule than the REST endpoints' "does this user own or share *this
particular* script", and it let anyone holding editor anywhere live-tail
any run whose id they learned.

Visibility follows the script: if you can see the script, you can see its
runs, which is what makes a shared script's history useful to the team it
is shared with.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.git import RepoScript
from app.models.script import ExecutionLog
from app.models.team import Team, TeamMembership
from app.models.user import User
from app.security import Role, role_of


async def editable_team_ids(db: AsyncSession, user: User) -> set[int]:
    """Teams whose shared repos/scripts this user may read and write.

    Identical to the Notes rule: admins get every team, everyone else gets
    the teams they hold 'editor' on. Team *viewers* are excluded because
    every user is a viewer of every team by default, so including them
    would share every team's automations with the whole company.
    """
    if role_of(user) == Role.admin:
        return set((await db.execute(select(Team.id))).scalars().all())
    result = await db.execute(
        select(TeamMembership.team_id).where(TeamMembership.user_id == user.id, TeamMembership.role == "editor")
    )
    return set(result.scalars().all())


def owns_or_shared(row, user: User, team_ids: set[int]) -> bool:
    """True when `row` is the user's own, or shared with a team they edit."""
    if row.team_id is not None:
        return row.team_id in team_ids
    return row.user_id == user.id


async def may_view_run(db: AsyncSession, user: User, run: ExecutionLog) -> bool:
    """Whether `user` is allowed to see this run and its output.

    When the script has since been deleted the script check cannot be
    made, so it falls back to the run's own owner - otherwise deleting a
    script would silently expose its history to everyone, or hide it from
    the person who ran it.
    """
    if run.repo_script_id is None:
        return False

    script = await db.get(RepoScript, run.repo_script_id)
    if script is None:
        return run.run_owner_id == user.id or role_of(user) == Role.admin

    return owns_or_shared(script, user, await editable_team_ids(db, user))


async def may_view_run_id(db: AsyncSession, user: User, run_id: str) -> bool:
    """Same check, addressed by the streaming `run_id` rather than the row.

    Returns False for an unknown id so that an unauthorized caller and a
    bad id are indistinguishable - otherwise the socket would confirm
    which run ids exist.
    """
    if not run_id:
        return False
    run = (await db.execute(select(ExecutionLog).where(ExecutionLog.run_id == run_id))).scalars().first()
    if run is None:
        return False
    return await may_view_run(db, user, run)
