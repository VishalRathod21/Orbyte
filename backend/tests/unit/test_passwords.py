from __future__ import annotations

import statistics
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from argon2 import PasswordHasher, Type

from nexus.core.security.passwords import (
    MAX_CONCURRENT_HASHES,
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    Argon2Parameters,
    PasswordPolicyError,
    PasswordService,
    validate_password_policy,
)
from nexus.core.tenancy import VerifiedCredential

GOOD = "correct horse battery staple"


@pytest.fixture(scope="module")
def svc() -> PasswordService:
    return PasswordService()


@pytest.fixture(scope="module")
def stored(svc: PasswordService) -> str:
    return svc.hash(GOOD)


# ---------------------------------------------------------------- hashing / configuration


def test_hash_is_argon2id_with_approved_parameters(stored: str) -> None:
    assert stored.startswith("$argon2id$v=19$m=19456,t=2,p=1$")
    assert GOOD not in stored


def test_salts_are_unique(svc: PasswordService) -> None:
    assert svc.hash(GOOD) != svc.hash(GOOD)


def test_verify_correct_and_incorrect(svc: PasswordService, stored: str) -> None:
    assert svc.verify(GOOD, stored).valid is True
    assert svc.verify(GOOD + "x", stored).valid is False
    assert svc.verify(GOOD.upper(), stored).valid is False


def test_unicode_is_nfkc_normalized(svc: PasswordService) -> None:
    # Fullwidth forms (U+FF41.. / U+FF10..), NFKC-equivalent to "password123456".
    fullwidth = "".join(chr(ord(c) + 0xFEE0) for c in "password123456")
    assert fullwidth != "password123456"
    assert svc.verify("password123456", svc.hash(fullwidth)).valid is True


def test_needs_rehash_when_parameters_change(svc: PasswordService) -> None:
    weak = PasswordService(Argon2Parameters(time_cost=1, memory_cost_kib=8192))
    legacy_hash = weak.hash(GOOD)
    check = svc.verify(GOOD, legacy_hash)
    assert check.valid is True
    assert check.needs_rehash is True
    assert svc.verify(GOOD, svc.hash(GOOD)).needs_rehash is False


# ---------------------------------------------------------------- policy


@pytest.mark.parametrize(
    "password",
    [
        "",
        "short",
        "x" * (MIN_PASSWORD_LENGTH - 1),
        "x" * (MAX_PASSWORD_LENGTH + 1),
        "a" * 12 + "\x00",
    ],
)
def test_policy_rejections_never_echo_the_password(password: str) -> None:
    with pytest.raises(PasswordPolicyError) as exc:
        validate_password_policy(password)
    if password:
        assert password not in str(exc.value)


@pytest.mark.parametrize("length", [MIN_PASSWORD_LENGTH, MAX_PASSWORD_LENGTH])
def test_policy_boundaries_accepted(svc: PasswordService, length: int) -> None:
    password = "p" * length
    assert svc.verify(password, svc.hash(password)).valid is True


def test_non_string_rejected(svc: PasswordService, stored: str) -> None:
    with pytest.raises(PasswordPolicyError):
        validate_password_policy(None)  # type: ignore[arg-type]
    assert svc.verify(None, stored).valid is False  # type: ignore[arg-type]


def test_overlong_password_fails_verification_without_raising(
    svc: PasswordService, stored: str
) -> None:
    assert svc.verify("x" * 10_000, stored).valid is False


# ---------------------------------------------------------------- malformed / foreign hashes


def test_malformed_and_foreign_hashes_fail_closed(svc: PasswordService) -> None:
    argon2i = PasswordHasher(type=Type.I).hash(GOOD)  # right password, wrong Argon2 variant
    argon2d = PasswordHasher(type=Type.D).hash(GOOD)
    for bad in (
        "",
        "garbage",
        "$argon2id$",
        "$argon2id$v=19$m=19456,t=2,p=1$not-base64$###",
        argon2i,
        argon2d,
        "$2b$12$abcdefghijklmnopqrstuuqwertyuiopasdfghjklzxcvbnm01234",  # bcrypt-shaped
        GOOD,  # a plaintext "hash" never verifies
        "$argon2id$" + "A" * 1000,
    ):
        assert svc.verify(GOOD, bad).valid is False, bad[:20]


# ---------------------------------------------------------------- user verification / dummy hash


def test_verified_credential_issued_only_on_success(svc: PasswordService, stored: str) -> None:
    user_id = uuid.uuid4()
    ok = svc.verify_user_password(user_id, GOOD, stored)
    assert isinstance(ok.credential, VerifiedCredential)
    assert ok.credential.user_id == user_id
    assert ok.valid
    assert svc.verify_user_password(user_id, "wrong password!!", stored).credential is None
    assert svc.verify_user_password(user_id, GOOD, None).credential is None  # unknown / SSO-only


def test_dummy_verification_always_fails(svc: PasswordService) -> None:
    assert svc.verify_dummy(GOOD).valid is False
    assert svc.verify_dummy("").valid is False


def test_unknown_user_costs_about_the_same_as_a_wrong_password(
    svc: PasswordService, stored: str
) -> None:
    """Timing mitigation: an unknown account (no hash) performs a full Argon2 verification."""

    def median(fn: object, runs: int = 7) -> float:
        samples = []
        for _ in range(runs):
            start = time.perf_counter()
            fn()  # type: ignore[operator]
            samples.append(time.perf_counter() - start)
        return statistics.median(samples)

    known = median(lambda: svc.verify_user_password(uuid.uuid4(), "wrong password!!", stored))
    unknown = median(lambda: svc.verify_user_password(uuid.uuid4(), "wrong password!!", None))
    assert 0.5 < unknown / known < 2.0, (known, unknown)


def test_service_repr_contains_no_hash(svc: PasswordService) -> None:
    assert "$argon2" not in repr(svc)


# ---------------------------------------------------------------- bounded working memory


class _CountingHasher:
    """Stands in for argon2's hasher and records how many operations overlap."""

    def __init__(self, real: PasswordHasher) -> None:
        self._real = real
        self._lock = threading.Lock()
        self.running = 0
        self.most_at_once = 0
        self.calls = 0
        self.threads: set[str] = set()

    def _enter(self) -> None:
        with self._lock:
            self.running += 1
            self.calls += 1
            self.threads.add(threading.current_thread().name)
            self.most_at_once = max(self.most_at_once, self.running)
        time.sleep(0.02)  # long enough for every waiting thread to pile up

    def _leave(self) -> None:
        with self._lock:
            self.running -= 1

    def hash(self, password: str) -> str:
        self._enter()
        try:
            return self._real.hash(password)
        finally:
            self._leave()

    def verify(self, stored_hash: str, password: str) -> bool:
        self._enter()
        try:
            return self._real.verify(stored_hash, password)
        finally:
            self._leave()

    def check_needs_rehash(self, stored_hash: str) -> bool:
        return self._real.check_needs_rehash(stored_hash)


def test_argon2_operations_at_once_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Milestone 6, L-1: each operation holds 19 MiB, and the allocator keeps one such block
    per thread that ever ran one. So a burst of sign-ins must not run one per caller thread:
    only the dedicated pool's few threads may. Every entry point (hash, verify, unknown user,
    rejected input) counts."""
    svc = PasswordService()
    stored = svc.hash(GOOD)
    counting = _CountingHasher(svc._hasher)
    monkeypatch.setattr(svc, "_hasher", counting)
    work: list[Any] = [
        lambda: svc.hash(GOOD),
        lambda: svc.verify(GOOD, stored),
        lambda: svc.verify("wrong horse battery staple", stored),
        lambda: svc.verify(GOOD, None),
        lambda: svc.verify_dummy(GOOD),
        lambda: svc.verify("x" * (MAX_PASSWORD_LENGTH + 1), stored),
    ]
    threads = 8 * MAX_CONCURRENT_HASHES
    start = threading.Barrier(threads)

    def one(i: int) -> None:
        start.wait(timeout=10)
        work[i % len(work)]()

    with ThreadPoolExecutor(max_workers=threads) as pool:
        list(pool.map(one, range(threads)))

    assert counting.calls == threads  # nothing skipped its Argon2 work
    assert counting.running == 0
    assert counting.most_at_once == MAX_CONCURRENT_HASHES  # bounded, and still parallel
    assert len(counting.threads) <= MAX_CONCURRENT_HASHES  # never on the callers' threads
    assert all(name.startswith("argon2") for name in counting.threads)


def test_a_failed_operation_does_not_use_up_the_pool(svc: PasswordService, stored: str) -> None:
    for _ in range(3 * MAX_CONCURRENT_HASHES):
        assert not svc.verify("wrong horse battery staple", stored).valid
        with pytest.raises(PasswordPolicyError):
            svc.hash("short")
    assert svc.verify(GOOD, stored).valid
