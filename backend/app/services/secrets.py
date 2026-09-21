"""Symmetric encryption for secrets Thanos must store and later re-use.

Passwords are hashed (one-way, see security.py) because nothing ever needs
to read them back. A GitHub PAT is the opposite case: the server has to
present the original value to `git` at clone time, so it must be stored
*reversibly*. Reversible means the stored form has to be useless on its
own - a leaked database file, a backup tarball pushed to the bucket, or a
snapshot handed to someone debugging must not hand over everyone's GitHub
credentials.

So tokens are encrypted with Fernet (AES-128-CBC + HMAC-SHA256, with the
authentication tag checked before decryption, so a tampered ciphertext is
rejected rather than silently decrypted to garbage).

**Key management.** The key is derived from `THANOS_SECRET_KEY` via HKDF
with a distinct `info` label, rather than being a separate setting. Two
reasons:

- One less mandatory secret to configure and rotate. `THANOS_SECRET_KEY`
  is already required in production (`main.py` refuses to start with the
  placeholder value), so this inherits that guarantee for free.
- The HKDF label keeps this key cryptographically independent of the one
  signing JWTs. Deriving both from the same input is fine; *using* the
  same bytes for both would not be.

The trade-off is deliberate and documented for the admin: rotating
`THANOS_SECRET_KEY` makes existing ciphertexts undecryptable. That is
handled as a normal, recoverable state (`decrypt` returns None, the UI
asks the user to re-enter their token) rather than an exception storm -
losing a PAT is a minor inconvenience, whereas refusing to start or
500-ing every request would be an outage.
"""

from __future__ import annotations

import base64

import structlog
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.config import settings

log = structlog.get_logger()

# Distinct per purpose: if Thanos ever encrypts a second kind of secret, it
# gets its own label and therefore its own key, so a bug that mixes up two
# ciphertext types fails closed instead of decrypting across purposes.
_PAT_KEY_INFO = b"thanos.git-credentials.v1"

# User-defined run secrets get their own derived key. Same reasoning as
# above, and here it also means a future decision to let admins export or
# re-key one store cannot accidentally act on the other.
_USER_SECRET_KEY_INFO = b"thanos.user-secrets.v1"

_key_cache: dict[bytes, Fernet] = {}


def _fernet(info: bytes = _PAT_KEY_INFO) -> Fernet:
    """A Fernet instance for `info`, derived from the app secret key.

    Cached because HKDF on every single encrypt/decrypt would be pointless
    work, and keyed by `info` so the cache can never serve one purpose's
    key to another.
    """
    cached = _key_cache.get(info)
    if cached is not None:
        return cached
    derived = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=info,
    ).derive(settings.secret_key.encode("utf-8"))
    fernet = Fernet(base64.urlsafe_b64encode(derived))
    _key_cache[info] = fernet
    return fernet


def reset_key_cache() -> None:
    """Drop the derived-key cache.

    Only needed by tests, which swap `settings.secret_key` between cases;
    without this they would keep encrypting under the first key they saw
    and the isolation they are asserting would be fake.
    """
    _key_cache.clear()


def encrypt(plaintext: str) -> str:
    """Encrypt a secret for storage. The result is URL-safe base64 text,
    so it round-trips through JSON, SQLite TEXT and backup tarballs
    without any encoding concerns."""
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt(ciphertext: str) -> str | None:
    """Recover a stored secret, or None if it cannot be read.

    None is a normal outcome, not an error: it means the ciphertext was
    written under a different `THANOS_SECRET_KEY` (the admin rotated it),
    or the row was corrupted/hand-edited. Callers surface it to the user as
    "re-enter your token", which is the only real remedy either way.
    """
    if not ciphertext:
        return None
    try:
        return _fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError):
        log.warning("secrets.decrypt_failed", reason="key rotated or ciphertext corrupt")
        return None


def last4(plaintext: str) -> str:
    """The trailing characters of a secret, safe to show back to its owner
    so they can tell *which* token they saved without revealing it. Short
    secrets yield an empty hint rather than leaking most of themselves."""
    return plaintext[-4:] if len(plaintext) >= 8 else ""


def encrypt_user_secret(plaintext: str) -> str:
    """Encrypt a user-defined run secret, under its own derived key."""
    return _fernet(_USER_SECRET_KEY_INFO).encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_user_secret(ciphertext: str) -> str | None:
    """Recover a user-defined run secret, or None if it cannot be read.

    Same contract as `decrypt`: None means the key was rotated or the row
    is corrupt, and callers turn that into "re-enter this secret". A run
    that hits it reports the specific secret by name and refuses to start,
    rather than launching with the variable silently unset - a script that
    quietly runs without its credential is a far worse failure than one
    that does not run at all.
    """
    if not ciphertext:
        return None
    try:
        return _fernet(_USER_SECRET_KEY_INFO).decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError):
        log.warning("secrets.user_secret_decrypt_failed", reason="key rotated or ciphertext corrupt")
        return None
