"""Tests for password hashing, JWT issuing, and role ranking."""

import pytest
from jose import jwt

from app.config import settings
from app.security import (
    LOGIN_MAX_ATTEMPTS,
    ROLE_RANK,
    Role,
    create_access_token,
    hash_password,
    register_login_failure,
    register_login_success,
    seconds_until_login_allowed,
    verify_password,
)


def test_hash_and_verify_roundtrip():
    hashed = hash_password("supersecret")
    assert hashed != "supersecret"
    assert verify_password("supersecret", hashed)
    assert not verify_password("wrongpassword", hashed)


def test_hash_password_handles_long_input_gracefully():
    # bcrypt truncates at 72 bytes; must not raise.
    long_pw = "x" * 200
    hashed = hash_password(long_pw)
    assert verify_password(long_pw, hashed)


def test_verify_password_bad_hash_returns_false_not_raise():
    assert verify_password("anything", "not-a-real-bcrypt-hash") is False


def test_create_access_token_roundtrip():
    token = create_access_token(subject="alice", role="operator")
    payload = jwt.decode(token, settings.secret_key, algorithms=[settings.algorithm])
    assert payload["sub"] == "alice"
    assert payload["role"] == "operator"


@pytest.mark.parametrize(
    "lower,higher",
    [(Role.viewer, Role.operator), (Role.operator, Role.admin), (Role.viewer, Role.admin)],
)
def test_role_rank_ordering(lower, higher):
    assert ROLE_RANK[lower] < ROLE_RANK[higher]


def test_login_lockout_after_max_attempts():
    username = "throttle-test-user"
    assert seconds_until_login_allowed(username) == 0
    for _ in range(LOGIN_MAX_ATTEMPTS):
        register_login_failure(username)
    assert seconds_until_login_allowed(username) > 0


def test_login_success_clears_lockout():
    username = "throttle-test-user-2"
    for _ in range(LOGIN_MAX_ATTEMPTS):
        register_login_failure(username)
    assert seconds_until_login_allowed(username) > 0
    register_login_success(username)
    assert seconds_until_login_allowed(username) == 0


def test_login_lockout_is_scoped_per_username():
    for _ in range(LOGIN_MAX_ATTEMPTS):
        register_login_failure("bruteforced-user")
    assert seconds_until_login_allowed("bruteforced-user") > 0
    assert seconds_until_login_allowed("innocent-bystander") == 0
