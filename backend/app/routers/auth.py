from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.features import Feature
from app.models.user import User
from app.models.user_preference import UserPreference
from app.schemas.auth import (
    PasswordChangeResult,
    SelfPasswordChange,
    Token,
    UserCreate,
    UserOut,
    UserUpdate,
)
from app.schemas.preferences import UserPreferences
from app.security import (
    MIN_PASSWORD_LENGTH,
    Role,
    create_access_token,
    get_current_user,
    hash_password,
    register_login_failure,
    register_login_success,
    require_feature,
    require_role,
    seconds_until_login_allowed,
    verify_password,
)
from app.seed import ensure_admin_team_memberships, ensure_default_viewer_memberships
from app.services import audit

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/login", response_model=Token)
async def login(
    request: Request,
    form: OAuth2PasswordRequestForm = Depends(),
    db: AsyncSession = Depends(get_db),
):
    wait_s = seconds_until_login_allowed(form.username)
    if wait_s > 0:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed attempts. Try again in {int(wait_s) + 1}s.",
        )

    result = await db.execute(select(User).where(User.username == form.username))
    user = result.scalar_one_or_none()
    if user is None or not verify_password(form.password, user.hashed_password) or not user.is_active:
        register_login_failure(form.username)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        )

    register_login_success(form.username)
    token = create_access_token(subject=user.username, role=user.role)
    await audit.record(
        db,
        actor=user.username,
        action="auth.login",
        ip=request.client.host if request.client else "",
    )
    return Token(access_token=token, role=user.role, username=user.username)


@router.get("/me", response_model=UserOut)
async def me(user: User = Depends(get_current_user)):
    return user


async def _load_preferences(db: AsyncSession, user: User) -> UserPreferences:
    """Read a user's stored preferences, tolerating anything unexpected in
    the blob. A preferences row that fails validation (hand-edited DB, a
    setting removed in a later release) must never stop someone logging in
    and using the app - the worst acceptable outcome is that they see the
    defaults."""
    row = await db.get(UserPreference, user.id)
    if row is None or not isinstance(row.data, dict):
        return UserPreferences()
    try:
        return UserPreferences.model_validate(row.data)
    except ValidationError:
        return UserPreferences()


@router.get("/me/preferences", response_model=UserPreferences)
async def get_own_preferences(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await _load_preferences(db, user)


@router.patch("/me/preferences", response_model=UserPreferences)
async def update_own_preferences(
    payload: UserPreferences,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Merge-update the caller's own preferences.

    Deliberately not audited: these are personal display settings changed
    often (every theme click), and logging them would bury the audit trail
    of things that actually matter under thousands of "changed density"
    entries.
    """
    merged = (await _load_preferences(db, user)).merge(payload)
    row = await db.get(UserPreference, user.id)
    if row is None:
        row = UserPreference(user_id=user.id, data=merged.model_dump())
        db.add(row)
    else:
        row.data = merged.model_dump()
    try:
        await db.commit()
    except IntegrityError:
        # Two tabs saving a setting at the same moment can both see "no row
        # yet" and both insert. Losing that race is harmless - the other
        # tab wrote the same user's preferences a millisecond ago - so
        # retry once against the row that now exists rather than failing a
        # save the user can't do anything about.
        await db.rollback()
        row = await db.get(UserPreference, user.id)
        if row is None:
            raise
        row.data = merged.model_dump()
        await db.commit()
    return merged


@router.patch("/me/password", response_model=PasswordChangeResult)
async def change_own_password(
    payload: SelfPasswordChange,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not verify_password(payload.current_password, user.hashed_password):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    if len(payload.new_password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"New password must be at least {MIN_PASSWORD_LENGTH} characters",
        )
    if payload.new_password == payload.current_password:
        raise HTTPException(status_code=400, detail="New password must be different from the current one")
    user.hashed_password = hash_password(payload.new_password)
    # Changing your password signs out every *other* session you have open
    # (another browser, a machine you forgot to lock). The caller keeps
    # working because they are handed a freshly-issued token below.
    user.sessions_valid_from = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(user)
    await audit.record(db, actor=user.username, action="user.change_own_password", target=user.username)
    return PasswordChangeResult(
        user=UserOut.model_validate(user),
        access_token=create_access_token(subject=user.username, role=user.role),
    )


@router.post("/users", response_model=UserOut, status_code=201)
async def create_user(
    payload: UserCreate,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_role(Role.admin)),
    _feature: None = Depends(require_feature(Feature.user_management)),
):
    username = payload.username.strip()
    existing = await db.execute(select(User).where(func.lower(User.username) == username.lower()))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail=f"A user named '{username}' already exists")
    # Always a viewer. Edit rights are per-application team memberships,
    # not a site-wide role - see `UserCreate`.
    user = User(
        username=username,
        hashed_password=hash_password(payload.password),
        role=Role.viewer.value,
    )
    db.add(user)
    try:
        await db.commit()
    except IntegrityError:
        # Two admins adding the same username at the same instant: the
        # SELECT above cannot prevent this, only the unique index can. Turn
        # the raw database error into the same clear 409 the pre-check
        # would have produced.
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"A user named '{username}' already exists") from None
    await db.refresh(user)
    # Every user gets 'viewer' access to every existing team's calendar by
    # default (an admin's new account additionally gets 'editor' on all of
    # them) - explicit editor access elsewhere stays opt-in, granted per-team.
    await ensure_admin_team_memberships(db)
    await ensure_default_viewer_memberships(db)
    await audit.record(
        db,
        actor=admin.username,
        action="user.create",
        target=user.username,
        detail={"role": user.role},
    )
    return user


@router.get("/users", response_model=list[UserOut])
async def list_users(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_role(Role.admin)),
    _feature: None = Depends(require_feature(Feature.user_management)),
):
    result = await db.execute(select(User))
    return list(result.scalars().all())


@router.patch("/users/{user_id}", response_model=UserOut)
async def update_user(
    user_id: int,
    payload: UserUpdate,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_role(Role.admin)),
    _feature: None = Depends(require_feature(Feature.user_management)),
):
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")

    changed: dict[str, object] = {}
    # Set by any change that must invalidate the target user's existing
    # sessions immediately rather than up to 12 hours later, when their
    # token happens to expire.
    revoke_sessions = False
    if payload.username is not None:
        new_username = payload.username.strip()
        if not new_username:
            raise HTTPException(status_code=400, detail="Username cannot be empty")
        if new_username != user.username:
            existing = await db.execute(
                select(User).where(func.lower(User.username) == new_username.lower(), User.id != user.id)
            )
            if existing.scalar_one_or_none() is not None:
                raise HTTPException(status_code=409, detail="Username already exists")
            old_username = user.username
            user.username = new_username
            changed["username"] = {"from": old_username, "to": new_username}
            # Audit log entries and any other free-text fields elsewhere
            # (task owner, notes, etc.) reference a user by username string
            # rather than a foreign key, so they intentionally keep showing
            # the old name for history already recorded before the rename -
            # only future actions will show the new one. Also note: this
            # invalidates any of that user's currently-active JWTs (the
            # token's `sub` claim is the username - see
            # `security.get_current_user`), so a renamed user must log in
            # again with their new username.
            revoke_sessions = True
    if payload.password is not None:
        if len(payload.password) < MIN_PASSWORD_LENGTH:
            raise HTTPException(
                status_code=400,
                detail=f"Password must be at least {MIN_PASSWORD_LENGTH} characters",
            )
        user.hashed_password = hash_password(payload.password)
        changed["password"] = "reset"
        # The whole point of an admin resetting a password is usually that
        # the old credentials are compromised. Leaving already-issued
        # tokens working would defeat it.
        revoke_sessions = True
    if payload.is_active is not None:
        if user.id == admin.id and not payload.is_active:
            raise HTTPException(status_code=400, detail="You cannot deactivate your own account")
        user.is_active = payload.is_active
        changed["is_active"] = payload.is_active
        if not payload.is_active:
            revoke_sessions = True

    if revoke_sessions:
        user.sessions_valid_from = datetime.now(timezone.utc)

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Username already exists") from None
    await db.refresh(user)
    if changed:
        await audit.record(
            db,
            actor=admin.username,
            action="user.update",
            target=user.username,
            detail=changed,
        )
    return user


@router.delete("/users/{user_id}", status_code=204)
async def delete_user(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_role(Role.admin)),
    _feature: None = Depends(require_feature(Feature.user_management)),
):
    if user_id == admin.id:
        raise HTTPException(status_code=400, detail="You cannot delete your own account")
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    username = user.username
    await db.delete(user)
    await db.commit()
    await audit.record(db, actor=admin.username, action="user.delete", target=username)
