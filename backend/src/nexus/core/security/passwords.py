"""Argon2id password hashing and verification (ADR-0012, plan §18.7).

* Argon2id only, with explicit parameters (OWASP baseline: m=19 MiB, t=2, p=1). Stored hashes are
  PHC strings ``$argon2id$...``; any other algorithm or variant is rejected at verification.
* Length policy: 12-128 characters, applied to the NFKC-normalized password, so equivalent
  Unicode spellings hash identically. Over-long input is rejected before hashing, so it can't
  be used as a CPU/memory exhaustion vector.
* Verification compares in constant time (inside libargon2). For unknown users or SSO-only
  accounts, :func:`verify_user_password` runs the same work against a dummy hash, so response
  time doesn't reveal whether an account exists.
* Successful verification is the only place that issues a ``VerifiedCredential`` (ADR-0011).
* Nothing here logs. Passwords and hashes never appear in exception messages or reprs.

Hashing is CPU-bound (~tens of ms). Async callers should run it in a worker thread.

Every Argon2 operation also needs its 19 MiB of working memory. All of them therefore run on
a small dedicated thread pool (``MAX_CONCURRENT_HASHES`` threads); the calling thread waits for
the result. That bounds how many run at once, and it bounds what is kept afterwards: glibc
gives each thread its own arena and keeps a freed block of this size in it, so when sign-ins
ran directly on the event loop's worker threads (up to 32), a burst left one 19 MiB block
behind per thread and the API sat at its memory limit from then on (Milestone 6, finding L-1).
"""

from __future__ import annotations

import contextlib
import os
import secrets
import unicodedata
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from typing import Final

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from nexus.core.tenancy import VerifiedCredential, _issue_verified_credential

MIN_PASSWORD_LENGTH: Final = 12
MAX_PASSWORD_LENGTH: Final = 128
ARGON2ID_PREFIX: Final = "$argon2id$"
_MAX_HASH_LENGTH: Final = 512
# Threads that ever run Argon2 in this process: 4 x 19 MiB = 76 MiB of working memory at most,
# in use or kept by the allocator, whatever the number of caller threads.
MAX_CONCURRENT_HASHES: Final = 4


def _new_hash_pool() -> ThreadPoolExecutor:
    return ThreadPoolExecutor(max_workers=MAX_CONCURRENT_HASHES, thread_name_prefix="argon2")


_hash_pool = _new_hash_pool()


def _reset_hash_pool_after_fork() -> None:
    # A forked child (a prefork worker) inherits the pool object but none of its threads.
    global _hash_pool  # noqa: PLW0603
    _hash_pool = _new_hash_pool()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_hash_pool_after_fork)


def _in_hash_pool[T](operation: Callable[..., T], *args: str) -> T:
    """Run one Argon2 operation on the dedicated pool and wait for it. Its exceptions are
    raised here, in the caller."""
    return _hash_pool.submit(operation, *args).result()


class PasswordPolicyError(ValueError):
    """The password does not satisfy the policy. The message never contains the password."""


@dataclass(frozen=True, slots=True)
class Argon2Parameters:
    time_cost: int = 2
    memory_cost_kib: int = 19_456
    parallelism: int = 1
    hash_len: int = 32
    salt_len: int = 16


DEFAULT_PARAMETERS: Final = Argon2Parameters()


@dataclass(frozen=True, slots=True)
class PasswordCheck:
    valid: bool
    needs_rehash: bool = False


@dataclass(frozen=True, slots=True)
class UserPasswordCheck:
    """Result of checking a specific user's password. ``credential`` is set only on success."""

    credential: VerifiedCredential | None
    needs_rehash: bool = False

    @property
    def valid(self) -> bool:
        return self.credential is not None


def normalize_password(password: str) -> str:
    if not isinstance(password, str):
        raise PasswordPolicyError("password must be a string")
    return unicodedata.normalize("NFKC", password)


def validate_password_policy(password: str) -> str:
    """Return the normalized password, or raise :class:`PasswordPolicyError`."""
    normalized = normalize_password(password)
    if len(normalized) < MIN_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    if len(normalized) > MAX_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"password must be at most {MAX_PASSWORD_LENGTH} characters")
    if "\x00" in normalized:
        raise PasswordPolicyError("password must not contain NUL characters")
    return normalized


class PasswordService:
    """Hashing and verification bound to one fixed parameter set."""

    def __init__(self, parameters: Argon2Parameters = DEFAULT_PARAMETERS) -> None:
        self.parameters = parameters
        self._hasher = PasswordHasher(
            time_cost=parameters.time_cost,
            memory_cost=parameters.memory_cost_kib,
            parallelism=parameters.parallelism,
            hash_len=parameters.hash_len,
            salt_len=parameters.salt_len,
            type=Type.ID,
        )
        # Same parameters as real hashes, so unknown-user verification costs the same.
        self._dummy_hash = _in_hash_pool(self._hasher.hash, secrets.token_urlsafe(32))

    def __repr__(self) -> str:
        return f"PasswordService(parameters={self.parameters!r})"

    def hash(self, password: str) -> str:
        return _in_hash_pool(self._hasher.hash, validate_password_policy(password))

    def verify(self, password: str, stored_hash: str | None) -> PasswordCheck:
        """Constant-time verification. Missing, malformed or non-Argon2id hashes simply fail
        (after equivalent dummy work)."""
        try:
            normalized = normalize_password(password)
        except PasswordPolicyError:
            self._burn()
            return PasswordCheck(valid=False)
        if stored_hash is None:
            self._burn(normalized)
            return PasswordCheck(valid=False)
        if len(normalized) > MAX_PASSWORD_LENGTH:
            # Burn equivalent work so over-long input isn't a timing oracle, then fail.
            self._burn()
            return PasswordCheck(valid=False)
        if not stored_hash.startswith(ARGON2ID_PREFIX) or len(stored_hash) > _MAX_HASH_LENGTH:
            self._burn()
            return PasswordCheck(valid=False)
        try:
            _in_hash_pool(self._hasher.verify, stored_hash, normalized)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return PasswordCheck(valid=False)
        return PasswordCheck(valid=True, needs_rehash=self._hasher.check_needs_rehash(stored_hash))

    def verify_dummy(self, password: str) -> PasswordCheck:
        """Perform a full verification against the dummy hash; always returns invalid."""
        self._burn(password)
        return PasswordCheck(valid=False)

    def verify_user_password(
        self, user_id: uuid.UUID, password: str, stored_hash: str | None
    ) -> UserPasswordCheck:
        """Check a user's password. ``stored_hash=None`` (unknown user, SSO-only account)
        performs dummy work and fails, keeping timing uniform."""
        check = self.verify(password, stored_hash)
        if not check.valid:
            return UserPasswordCheck(credential=None)
        return UserPasswordCheck(
            credential=_issue_verified_credential(user_id), needs_rehash=check.needs_rehash
        )

    def _burn(self, password: object = None) -> None:
        candidate = password if isinstance(password, str) else ""
        candidate = unicodedata.normalize("NFKC", candidate)[:MAX_PASSWORD_LENGTH] or "x"
        with contextlib.suppress(VerifyMismatchError, VerificationError, InvalidHashError):
            _in_hash_pool(self._hasher.verify, self._dummy_hash, candidate)


@lru_cache(maxsize=1)
def default_password_service() -> PasswordService:
    return PasswordService()
