from pydantic import BaseModel, ConfigDict, Field


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: str
    username: str


# Anchored so it cannot match a username with leading/trailing whitespace or
# newlines, and narrow enough that a username is always safe to render in a
# log line, an audit entry, or the UI without escaping. Length is bounded to
# match the column (String(64)) so an over-long name is a clean 422 rather
# than a database error.
USERNAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._@+-]{1,63}$"
# bcrypt silently ignores anything past 72 bytes, so accepting longer
# passwords would be lying to the user about what was stored.
MAX_PASSWORD_LENGTH = 72


class UserCreate(BaseModel):
    """A new account.

    There is deliberately no `role` here. Every account is created as a
    plain viewer; the only thing that varies between people is which
    applications they hold *editor* membership on, which is granted
    per-team on the Users page. Site admin is a fixed, seeded property of
    the operator's own account and is never handed out through the API.
    """

    username: str = Field(pattern=USERNAME_PATTERN)
    password: str = Field(min_length=8, max_length=MAX_PASSWORD_LENGTH)


class UserUpdate(BaseModel):
    """An admin edit to somebody else's account.

    As with `UserCreate`, `role` is intentionally absent - see that
    docstring. Renaming, resetting a password and deactivating are the
    only things an admin needs, and none of them can escalate privilege.
    """

    username: str | None = Field(default=None, pattern=USERNAME_PATTERN)
    password: str | None = Field(default=None, min_length=8, max_length=MAX_PASSWORD_LENGTH)
    is_active: bool | None = None


class SelfPasswordChange(BaseModel):
    current_password: str = Field(max_length=MAX_PASSWORD_LENGTH)
    new_password: str = Field(min_length=8, max_length=MAX_PASSWORD_LENGTH)


class UserOut(BaseModel):
    id: int
    username: str
    role: str
    is_active: bool

    model_config = ConfigDict(from_attributes=True)


class PasswordChangeResult(BaseModel):
    """Changing your own password revokes every session you have open,
    including the one making the request - so a replacement token is
    handed back with the response. Without it the user would be logged out
    of the tab they just used, which looks exactly like a failure."""

    user: UserOut
    access_token: str
