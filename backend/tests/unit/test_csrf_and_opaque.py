from __future__ import annotations

import hashlib
import secrets
import uuid

import pytest

from nexus.core.security.csrf import CsrfError, CsrfFailure, CsrfTokens, check_request
from nexus.core.security.opaque import (
    InvalidOpaqueTokenError,
    new_refresh_token,
    refresh_token_digest,
)

SECRET = secrets.token_bytes(48)
OLD = secrets.token_bytes(48)
ORIGINS = ("https://app.example.com",)


# ---------------------------------------------------------------- CSRF binding


def test_issue_and_verify_bound_to_session() -> None:
    tokens = CsrfTokens(SECRET)
    sid = uuid.uuid4()
    token = tokens.issue(sid)
    assert tokens.verify(token, sid).rotated is False
    with pytest.raises(CsrfError) as exc:
        tokens.verify(token, uuid.uuid4())  # another session
    assert exc.value.reason is CsrfFailure.SIGNATURE
    assert token not in str(exc.value)


def test_tokens_are_unique_per_issue() -> None:
    sid = uuid.uuid4()
    assert CsrfTokens(SECRET).issue(sid) != CsrfTokens(SECRET).issue(sid)


@pytest.mark.parametrize("bad", ["", "abc", "a.b", "x" * 500, "!!!.???", None])
def test_malformed_tokens_rejected(bad: object) -> None:
    with pytest.raises(CsrfError):
        CsrfTokens(SECRET).verify(bad, uuid.uuid4())  # type: ignore[arg-type]


def test_rotation_previous_secret_validates_but_new_tokens_use_current() -> None:
    sid = uuid.uuid4()
    old_token = CsrfTokens(OLD).issue(sid)
    rotating = CsrfTokens(SECRET, [OLD])
    assert rotating.verify(old_token, sid).rotated is True  # caller must re-issue
    new_token = rotating.issue(sid)
    assert rotating.verify(new_token, sid).rotated is False
    with pytest.raises(CsrfError):
        CsrfTokens(OLD).verify(new_token, sid)  # new tokens are never signed with old secrets
    with pytest.raises(CsrfError):
        CsrfTokens(SECRET).verify(old_token, sid)  # window closed


def test_short_secret_rejected_and_repr_hides_secrets() -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        CsrfTokens(b"short")
    assert SECRET.hex() not in repr(CsrfTokens(SECRET, [OLD]))


# ---------------------------------------------------------------- request checks


def test_request_checks_pass() -> None:
    token = "abc.def"
    assert (
        check_request(
            header_token=token,
            cookie_token=token,
            origin=ORIGINS[0],
            sec_fetch_site="same-origin",
            allowed_origins=ORIGINS,
        )
        == token
    )
    assert (
        check_request(
            header_token=token,
            cookie_token=token,
            origin=None,
            sec_fetch_site=None,
            allowed_origins=(),
        )
        == token
    )


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"header_token": None}, CsrfFailure.MISSING),
        ({"cookie_token": None}, CsrfFailure.MISSING),
        ({"header_token": "abc.xyz"}, CsrfFailure.MISMATCH),
        ({"origin": "https://evil.example"}, CsrfFailure.ORIGIN),
        ({"origin": "null"}, CsrfFailure.ORIGIN),
        ({"sec_fetch_site": "cross-site"}, CsrfFailure.FETCH_SITE),
    ],
)
def test_request_checks_fail(kwargs: dict[str, object], reason: CsrfFailure) -> None:
    base: dict[str, object] = {
        "header_token": "abc.def",
        "cookie_token": "abc.def",
        "origin": None,
        "sec_fetch_site": None,
        "allowed_origins": ORIGINS,
    }
    base.update(kwargs)
    with pytest.raises(CsrfError) as exc:
        check_request(**base)  # type: ignore[arg-type]
    assert exc.value.reason is reason


# ---------------------------------------------------------------- opaque refresh tokens


def test_refresh_tokens_are_random_256_bit_and_hashed() -> None:
    a, b = new_refresh_token(), new_refresh_token()
    assert a.value != b.value
    assert len(a.value) == 43
    assert a.digest == hashlib.sha256(a.value.encode()).digest()
    assert refresh_token_digest(a.value) == a.digest
    assert a.value not in repr(a)


@pytest.mark.parametrize("bad", ["", "short", "x" * 44, "a" * 42 + "!", None])
def test_malformed_refresh_token_rejected(bad: object) -> None:
    with pytest.raises(InvalidOpaqueTokenError):
        refresh_token_digest(bad)  # type: ignore[arg-type]
