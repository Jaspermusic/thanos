"""Password hashing + JWT issuing/verification + role-based access control."""

from __future__ import annotations

import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from enum import Enum

import bcrypt
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import features
from app.config import settings
from app.database import get_db
from app.features import Feature
from app.models.team import TeamMembership
from app.models.user import User

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")

# Every place a password is created/changed (signup, admin reset, self
# change) funnels through this one constant so the policy can never drift
# between endpoints.
MIN_PASSWORD_LENGTH = 8


class Role(str, Enum):
    admin = "admin"  # full control: manage users, scripts, everything
    operator = "operator"  # can manage tasks/recurring and run scripts
    viewer = "viewer"  # read-only


ROLE_RANK = {Role.viewer: 0, Role.operator: 1, Role.admin: 2}


def hash_password(password: str) -> str:
    # bcrypt has a hard 72-byte input limit; truncate defensively rather than error.
    return bcrypt.hashpw(password.encode("utf-8")[:72], bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode("utf-8")[:72], hashed.encode("utf-8"))
    except ValueError:
        return False


def create_access_token(subject: str, role: str) -> str:
    """Issue a signed session token.

    `iat` (issued-at) is not decoration: it is what lets an admin actually
    revoke a session. Resetting someone's password or deactivating them
    stamps `User.sessions_valid_from`, and `get_current_user` refuses any
    token issued before that moment - otherwise a leaked token would keep
    working for the rest of its lifetime no matter what the admin did.

    The `role` claim is informational only (the UI reads it); every
    authorization decision re-reads the role from the database, so a role
    change takes effect on the very next request rather than at token
    expiry.
    """
    now = datetime.now(timezone.utc)
    expire = now + timedelta(minutes=settings.access_token_expire_minutes)
    payload = {"sub": subject, "role": role, "exp": expire, "iat": now}
    return jwt.encode(payload, settings.secret_key, algorithm=settings.algorithm)


def role_of(user: User) -> Role:
    """The user's site role, tolerating a corrupt/unknown value in the
    database by falling back to the least privileged one. A hand-edited or
    partially-migrated row must never grant access it shouldn't - and it
    must never crash every request that user makes either, which is what a
    bare `Role(user.role)` would do."""
    try:
        return Role(user.role)
    except ValueError:
        return Role.viewer


# --- Login brute-force throttling ---
# Deliberately a simple in-process dict, not Redis/a DB table: this app runs
# as a single uvicorn worker (see run.sh), so there's only ever one process
# to keep this state in sync with, and it only needs to survive for a few
# minutes at a time - a restart clearing it is a non-issue. Keyed by
# username (not IP) since that's what actually matters for "can this
# account be brute-forced", and it degrades gracefully if a well-meaning
# person on a shared IP mistypes their own password a lot.
LOGIN_MAX_ATTEMPTS = 5
LOGIN_LOCKOUT_SECONDS = 60
# Hard ceiling on how many usernames we track at once. The dict is keyed by
# whatever string the client sent, so without this an attacker spraying
# random usernames would grow it forever - unbounded memory growth from
# unauthenticated input. Well past any real deployment's user count, so
# legitimate users are never evicted in practice.
LOGIN_FAILURE_MAX_KEYS = 10_000
_login_failures: dict[str, list[float]] = defaultdict(list)


def _prune_login_failures(now: float) -> None:
    """Drop usernames whose lockout window has fully expired. Called only
    when the dict is over its ceiling, so the normal path stays O(1)."""
    cutoff = now - LOGIN_LOCKOUT_SECONDS
    for username in [u for u, attempts in _login_failures.items() if not attempts or attempts[-1] < cutoff]:
        del _login_failures[username]
    if len(_login_failures) > LOGIN_FAILURE_MAX_KEYS:
        # Everything still in-window and still over budget: this is an
        # active spray. Forget the oldest entries; the worst case is that a
        # genuine attacker gets a few extra guesses on those accounts,
        # which is far better than exhausting memory.
        for username in sorted(_login_failures, key=lambda u: _login_failures[u][-1])[: LOGIN_FAILURE_MAX_KEYS // 2]:
            del _login_failures[username]


def register_login_failure(username: str) -> None:
    now = time.monotonic()
    if len(_login_failures) >= LOGIN_FAILURE_MAX_KEYS and username not in _login_failures:
        _prune_login_failures(now)
    attempts = _login_failures[username]
    attempts.append(now)
    cutoff = now - LOGIN_LOCKOUT_SECONDS
    _login_failures[username] = [t for t in attempts if t >= cutoff]


def register_login_success(username: str) -> None:
    _login_failures.pop(username, None)


def seconds_until_login_allowed(username: str) -> float:
    """0 if this username may attempt a login right now, otherwise how many
    seconds remain in its lockout window."""
    now = time.monotonic()
    cutoff = now - LOGIN_LOCKOUT_SECONDS
    attempts = [t for t in _login_failures.get(username, []) if t >= cutoff]
    _login_failures[username] = attempts
    if len(attempts) < LOGIN_MAX_ATTEMPTS:
        return 0.0
    oldest_in_window = attempts[0]
    return max(0.0, LOGIN_LOCKOUT_SECONDS - (now - oldest_in_window))


async def authenticate_token(token: str, db: AsyncSession) -> User | None:
    """Resolve a bearer token to a live, active user, or None if it is
    invalid, expired, revoked, or belongs to a deleted/disabled account.

    Shared by the HTTP dependency below and the WebSocket handshake so
    there is exactly one implementation of "is this token good?" - a second
    copy is how an endpoint ends up quietly not checking something.
    """
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[settings.algorithm])
    except JWTError:
        return None
    username = payload.get("sub")
    if not isinstance(username, str) or not username:
        return None

    result = await db.execute(select(User).where(User.username == username))
    user = result.scalar_one_or_none()
    if user is None or not user.is_active:
        return None

    # Session revocation: any token minted before the user's
    # `sessions_valid_from` watermark is dead, even though its signature and
    # expiry are still perfectly valid. Stamped whenever an admin resets a
    # password or deactivates an account.
    if user.sessions_valid_from is not None:
        issued_at = payload.get("iat")
        if not isinstance(issued_at, (int, float)):
            # Pre-dates the `iat` claim, so we cannot prove it was issued
            # after the revocation - assume the worst and reject it.
            return None
        valid_from = user.sessions_valid_from
        if valid_from.tzinfo is None:  # SQLite round-trips DateTime as naive UTC
            valid_from = valid_from.replace(tzinfo=timezone.utc)
        # One second of slack absorbs the truncation to whole seconds that
        # JWT's numeric-date encoding performs on `iat`.
        if issued_at + 1 < valid_from.timestamp():
            return None
    return user


async def get_current_user(token: str = Depends(oauth2_scheme), db: AsyncSession = Depends(get_db)) -> User:
    user = await authenticate_token(token, db)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def has_any_editor_membership(db: AsyncSession, user: User) -> bool:
    """Whether the user holds 'editor' on at least one application.

    This is what makes someone an operator in practice. Accounts have no
    site-wide role to hand out any more (see `schemas/auth.py`'s
    `UserCreate`): everybody is created as a viewer, and the only thing
    that varies is which applications they were granted edit access to.
    Without this, the operator-gated endpoints below - running scripts,
    managing schedules and environment tags, reading the audit log -
    would be reachable by nobody but the site admin.
    """
    result = await db.execute(
        select(TeamMembership.id).where(TeamMembership.user_id == user.id, TeamMembership.role == "editor").limit(1)
    )
    return result.scalar_one_or_none() is not None


def require_role(minimum: Role):
    """FastAPI dependency factory: require the current user to have at least
    `minimum` privilege (viewer < operator < admin).

    `Role.operator` is satisfied either by the site role or by holding
    editor rights on any one application - see `has_any_editor_membership`.
    """

    async def _checker(
        user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
    ) -> User:
        if ROLE_RANK[role_of(user)] >= ROLE_RANK[minimum]:
            return user
        if minimum is Role.operator and await has_any_editor_membership(db, user):
            return user
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "You need edit access to at least one application to do this"
                if minimum is Role.operator
                else f"Requires '{minimum.value}' role or higher"
            ),
        )

    return _checker


async def get_team_role(db: AsyncSession, user: User, team_id: int) -> str | None:
    """The user's membership role ('viewer' | 'editor') on a given team, or
    None if they aren't a member at all. This is a separate axis from the
    site-wide `User.role` - see `models/team.py`'s `TeamMembership`
    docstring."""
    result = await db.execute(
        select(TeamMembership.role).where(TeamMembership.team_id == team_id, TeamMembership.user_id == user.id)
    )
    return result.scalar_one_or_none()


async def can_edit_team(db: AsyncSession, user: User, team_id: int | None) -> bool:
    """Whether `user` may create/edit/delete/reschedule a task or release
    train belonging to `team_id`. Site admins always can (a global escape
    hatch). Otherwise the user must hold the 'editor' role on that specific
    team's membership. A `team_id` of None (a one-off task/train that hasn't
    been assigned to a team yet - e.g. legacy data pending migration) is
    editable only by a site admin, so nothing is silently wide-open before
    an admin explicitly sets up team ownership."""
    if role_of(user) == Role.admin:
        return True
    if team_id is None:
        return False
    role = await get_team_role(db, user, team_id)
    return role == "editor"


async def assert_can_edit_team(db: AsyncSession, user: User, team_id: int | None) -> None:
    """Same check as `can_edit_team`, raising a 403 instead of returning a
    bool - the common case for mutating endpoints in routers/tasks.py and
    routers/recurring.py."""
    if not await can_edit_team(db, user, team_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You don't have edit access to this team's calendar",
        )


def require_feature(feature: Feature):
    """FastAPI dependency factory: refuse a route whose feature is switched off.

    A feature can be off either because the deployment mode does not
    support it (local mode has no Users or Teams) or because an operator
    turned it off in Settings.

    Returns **404**, not 403, and deliberately so. A disabled feature does
    not exist as a concept, so "not found" is the honest answer; 403 would
    imply the capability exists and you merely lack permission, which
    invites someone to go hunting for the account that has it. The frontend
    hides these areas anyway - this exists so the guarantee holds even when
    the UI is bypassed.
    """

    async def _checker() -> None:
        if not features.is_enabled(feature):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="This feature is turned off",
            )

    return _checker
