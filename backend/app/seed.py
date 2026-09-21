"""Startup seeding.

Things that happen here, all idempotent and all safe to run on every boot:
  1. Create the default admin user, but only while the users table is
     completely empty (a first-run bootstrap, never a reset).
  2. In local mode, keep the admin password in sync with .env (see the
     comment on ``_sync_local_admin_password`` for the reasoning).
  3. Make sure team memberships are consistent - admins belong to every
     team, and every account has at least viewer access to the default
     teams.
  4. In local mode, auto-provision a hidden default workspace (Team + App
     + Release) so tasks can be created without choosing an application.

The one-time importer for the original Streamlit prototype's YAML files
used to live here too; it was removed once every deployment had migrated,
along with the prototype itself.
"""

from __future__ import annotations

from datetime import datetime, timezone

import structlog
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.task import AppEntity, Release
from app.models.team import Team, TeamMembership
from app.models.user import User
from app.security import hash_password, verify_password

log = structlog.get_logger()

# Stable identifiers for the single workspace auto-provisioned in local
# mode. Routers import these to default task/recurring-train creation to
# this workspace when the client sends no team/app/release.
LOCAL_TEAM_KEY = "local"
LOCAL_TEAM_NAME = "My Workspace"
LOCAL_APP_NAME = "General"
LOCAL_RELEASE_NAME = "Default"


async def seed_admin(db: AsyncSession) -> None:
    result = await db.execute(select(User))
    if result.first() is not None:
        return  # already has users, don't touch
    admin = User(
        username=settings.seed_admin_username,
        hashed_password=hash_password(settings.seed_admin_password),
        role="admin",
    )
    db.add(admin)
    await db.commit()
    log.info("seed.admin_created", username=admin.username)


async def sync_local_admin_password(db: AsyncSession) -> None:
    """In local mode, keep .env as the authoritative password source.

    The reasoning: a local install has exactly one account and no other
    admin to reset it. If the user changes the password in the UI but
    later forgets and edits .env instead (the natural thing to do on a
    laptop), they'd be locked out with no recovery path. Making .env
    authoritative means the password in .env *always* works, and if
    someone did change it via the UI they just need to update .env to
    match (or accept that .env will overwrite it on next boot).

    We only act when the stored hash no longer matches .env — if they're
    already in sync (the common case) we skip the bcrypt-hash cost and
    log nothing.
    """
    from app.features import is_local

    if not is_local():
        return

    result = await db.execute(select(User).where(User.username == settings.seed_admin_username))
    admin = result.scalar_one_or_none()
    if admin is None:
        return

    if verify_password(settings.seed_admin_password, admin.hashed_password):
        return  # already in sync

    admin.hashed_password = hash_password(settings.seed_admin_password)
    # Retire tokens issued against the old password, exactly as an ordinary
    # password change does (routers/auth.py). Someone who edits .env because
    # they believe the old password leaked would reasonably expect any live
    # session to stop working - a reset that leaves existing tokens valid is
    # not really a reset.
    admin.sessions_valid_from = datetime.now(timezone.utc)
    await db.commit()
    log.warning(
        "seed.local_admin_password_reset",
        username=admin.username,
        reason="Stored password did not match THANOS_SEED_ADMIN_PASSWORD in .env; "
        ".env is authoritative in local mode, so the stored password was "
        "overwritten. If you set a password via the UI and want to keep it, "
        "update THANOS_SEED_ADMIN_PASSWORD in .env to match.",
    )


async def ensure_admin_team_memberships(db: AsyncSession) -> None:
    """Every site admin gets an 'editor' membership on every team that
    exists but doesn't have them yet. Runs on every startup (cheap,
    idempotent) rather than only once, so it also self-heals for teams
    created later by `database._migrate_team_ownership` on an upgrade, and
    for any new admin account created after teams already existed."""
    admins = (await db.execute(select(User).where(User.role == "admin"))).scalars().all()
    if not admins:
        return
    teams = (await db.execute(select(Team))).scalars().all()
    if not teams:
        return
    existing = {(m.team_id, m.user_id) for m in (await db.execute(select(TeamMembership))).scalars().all()}
    added = False
    for team in teams:
        for admin in admins:
            if (team.id, admin.id) in existing:
                continue
            db.add(TeamMembership(team_id=team.id, user_id=admin.id, role="editor"))
            added = True
    if added:
        await db.commit()
        log.info("seed.admin_team_memberships_ensured")


async def ensure_local_workspace(db: AsyncSession) -> None:
    """In local mode, get-or-create the single hidden workspace hierarchy
    (Team → AppEntity → Release) so that task and recurring-train creation
    can default to it when the client sends no team/app/release.

    Idempotent: runs on every boot and never creates duplicates, even if
    two startups race (the unique constraints on teams.key, apps
    (name, team_id), and releases (app_id, name) all protect against that;
    IntegrityError from a loser is caught and the winner's row is re-read,
    matching the get-or-create pattern established by
    ``_get_or_create_release`` in ``routers/tasks.py``).

    In server mode this is a no-op — the function returns immediately.
    """
    from app.features import is_local

    if not is_local():
        return

    # --- Team ---
    result = await db.execute(select(Team).where(Team.key == LOCAL_TEAM_KEY))
    team = result.scalar_one_or_none()
    if team is None:
        team = Team(key=LOCAL_TEAM_KEY, name=LOCAL_TEAM_NAME)
        db.add(team)
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            result = await db.execute(select(Team).where(Team.key == LOCAL_TEAM_KEY))
            team = result.scalar_one()

    # --- App ---
    result = await db.execute(select(AppEntity).where(AppEntity.name == LOCAL_APP_NAME, AppEntity.team_id == team.id))
    app = result.scalar_one_or_none()
    if app is None:
        app = AppEntity(name=LOCAL_APP_NAME, team_id=team.id)
        db.add(app)
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            result = await db.execute(
                select(AppEntity).where(AppEntity.name == LOCAL_APP_NAME, AppEntity.team_id == team.id)
            )
            app = result.scalar_one()

    # --- Release ---
    result = await db.execute(select(Release).where(Release.app_id == app.id, Release.name == LOCAL_RELEASE_NAME))
    release = result.scalar_one_or_none()
    if release is None:
        release = Release(app_id=app.id, name=LOCAL_RELEASE_NAME)
        db.add(release)
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            result = await db.execute(
                select(Release).where(Release.app_id == app.id, Release.name == LOCAL_RELEASE_NAME)
            )
            release = result.scalar_one()

    await db.commit()
    log.info(
        "seed.local_workspace_ready",
        team_id=team.id,
        app_id=app.id,
        release_id=release.id,
    )


async def ensure_default_viewer_memberships(db: AsyncSession) -> None:
    """Everyone can view every team's calendar by default - explicit
    'editor' access is opt-in and granted per-team by an admin. This fills
    in a 'viewer' membership row for any (user, team) pair that has no
    membership at all yet, without ever touching or downgrading an
    existing row (so a team's editors stay editors). Runs on every startup
    and also right after a new user or a new team is created, so access is
    immediate rather than waiting for the next restart."""
    users = (await db.execute(select(User))).scalars().all()
    if not users:
        return
    teams = (await db.execute(select(Team))).scalars().all()
    if not teams:
        return
    existing = {(m.team_id, m.user_id) for m in (await db.execute(select(TeamMembership))).scalars().all()}
    added = False
    for team in teams:
        for user in users:
            if (team.id, user.id) in existing:
                continue
            db.add(TeamMembership(team_id=team.id, user_id=user.id, role="viewer"))
            added = True
    if added:
        await db.commit()
        log.info("seed.default_viewer_memberships_ensured")
