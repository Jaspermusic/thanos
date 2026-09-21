"""Which secrets a given run is allowed to see, and how they reach it.

This is the whole access-control decision for run secrets in one place,
deliberately kept out of both the router (which is about HTTP) and
`repo_runner` (which is about not letting a process hurt the host). If
there is ever a question of "could user A's script read user B's secret",
the answer is entirely in `resolve_for_run`.

The rule is the same one Notes and repo scripts already use:

- a **personal** secret is visible only to the user the run executes as;
- a **team** secret is visible to that team's *editors*.

Team viewers are excluded, and that exclusion is the important one: this
app auto-enrols every new account as a viewer of every team, so "is a
member" is true for everybody and would effectively publish every team
secret to the entire company. Editor membership is the only meaningful
signal here, exactly as it is everywhere else in Thanos.

Precedence when both exist: personal wins over team. A user overriding a
shared value for their own runs is the expected case (pointing at a
sandbox account instead of the shared one), and resolving it the other way
would mean a team could silently redirect somebody's run.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

import structlog
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.git import UserSecret
from app.models.team import TeamMembership
from app.services import secrets as secrets_service

log = structlog.get_logger()

EDITOR_ROLES = ("editor",)
"""Matches `routers/git._editable_team_ids`, which is the app's single
definition of "can edit this team". Kept as a tuple only so widening it
later is a one-line change in one place.

Note what is deliberately *absent*: the admin short-circuit that
`_editable_team_ids` has. There is no admin access to secrets anywhere in
Thanos - not to read a value, and (unlike every other object in the app)
not to manage one either. See `routers/git._get_secret_or_404` for why
"manage but never read" was rejected as a middle ground: an admin able to
replace a value can substitute one they know and read it back out of the
next run, so the distinction protects nothing. If an admin needs a team's
secret they join the team as an editor, which leaves a record."""


@dataclass(frozen=True)
class ResolvedSecrets:
    """Everything a run needs to know about its secrets."""

    values: dict[str, str]
    """name -> plaintext, ready to merge into the child's environment."""
    ids: list[int]
    """Rows to stamp `last_used_at` on once the run actually starts."""
    unreadable: list[str]
    """Names whose ciphertext could not be decrypted, i.e. the app's secret
    key was rotated after they were saved. Surfaced to the user by name and
    treated as fatal by the caller - a script silently running without its
    credential is a worse outcome than one that refuses to start."""
    sources: dict[str, str]
    """name -> 'personal' or a team name, so the run log can show where each
    value came from without showing the value."""


async def editor_team_ids(db: AsyncSession, user_id: int) -> set[int]:
    """Teams this user can edit. See the module docstring for why viewer
    membership is not enough."""
    result = await db.execute(
        select(TeamMembership.team_id).where(
            TeamMembership.user_id == user_id,
            TeamMembership.role.in_(EDITOR_ROLES),
        )
    )
    return set(result.scalars().all())


def visibility_filter(user_id: int, team_ids: set[int]):
    """SQL predicate for "secrets this user may see"."""
    clauses = [UserSecret.user_id == user_id]
    if team_ids:
        clauses.append(UserSecret.team_id.in_(team_ids))
    return or_(*clauses)


async def visible_to(db: AsyncSession, user_id: int) -> list[UserSecret]:
    """Every secret the user can see, personal and team, newest name order."""
    team_ids = await editor_team_ids(db, user_id)
    result = await db.execute(select(UserSecret).where(visibility_filter(user_id, team_ids)).order_by(UserSecret.name))
    return list(result.scalars().all())


async def resolve_for_run(db: AsyncSession, user_id: int, team_names: dict[int, str] | None = None) -> ResolvedSecrets:
    """Decrypt every secret the run's identity is entitled to.

    Note the run's identity, not the caller's: a scheduled run executes as
    the user who created the schedule (`RepoScriptSchedule.user_id`), so
    putting a script on a cron cannot widen what it can read.
    """
    rows = await visible_to(db, user_id)

    values: dict[str, str] = {}
    ids: list[int] = []
    unreadable: list[str] = []
    sources: dict[str, str] = {}
    names = team_names or {}

    # Personal last so it overwrites the team value of the same name -
    # see the precedence note in the module docstring.
    for row in sorted(rows, key=lambda r: r.team_id is None):
        plaintext = secrets_service.decrypt_user_secret(row.encrypted_value)
        if plaintext is None:
            if row.name not in unreadable:
                unreadable.append(row.name)
            continue
        values[row.name] = plaintext
        sources[row.name] = "personal" if row.team_id is None else names.get(row.team_id, f"team #{row.team_id}")
        ids.append(row.id)

    # A name that resolved from another scope is not actually missing.
    unreadable = [name for name in unreadable if name not in values]
    return ResolvedSecrets(values=values, ids=ids, unreadable=unreadable, sources=sources)


async def mark_used(db: AsyncSession, secret_ids: list[int]) -> None:
    """Stamp `last_used_at`. Best-effort by design - failing to record that
    a secret was used must never fail the run that used it."""
    if not secret_ids:
        return
    try:
        await db.execute(
            update(UserSecret).where(UserSecret.id.in_(secret_ids)).values(last_used_at=datetime.now(timezone.utc))
        )
        await db.commit()
    except Exception as exc:  # noqa: BLE001 - telemetry must not break execution
        await db.rollback()
        log.warning("user_secrets.mark_used_failed", error=str(exc))
