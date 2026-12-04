"""Opaque keyset cursors: round trips and rejection of anything this API did not issue."""

from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime
from unittest import mock

import pytest

from nexus import cli
from nexus.core.pagination import (
    MAX_CURSOR_LENGTH,
    InvalidCursorError,
    decode_id_cursor,
    decode_time_id_cursor,
    encode_cursor,
)
from nexus.core.security.opaque import (
    InvalidOpaqueTokenError,
    invitation_token_digest,
    new_invitation_token,
)


def _raw(value: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")


def test_id_cursor_round_trip() -> None:
    ident = uuid.uuid4()
    assert decode_id_cursor(encode_cursor(str(ident))) == ident


def test_time_id_cursor_round_trip() -> None:
    when, ident = datetime(2026, 11, 22, 10, 30, 15, 123456, tzinfo=UTC), uuid.uuid4()
    assert decode_time_id_cursor(encode_cursor(when.isoformat(), str(ident))) == (when, ident)


@pytest.mark.parametrize(
    "cursor",
    [
        "",
        "!!!",
        "x" * (MAX_CURSOR_LENGTH + 1),
        _raw("not a list"),
        _raw([]),
        _raw(["a", "b"]),  # wrong arity
        _raw([1]),  # not a string
        _raw(["not-a-uuid"]),
        base64.urlsafe_b64encode(b"\xff\xfe").decode(),  # not JSON / not UTF-8
    ],
)
def test_bad_id_cursors(cursor: str) -> None:
    with pytest.raises(InvalidCursorError):
        decode_id_cursor(cursor)


@pytest.mark.parametrize(
    "cursor",
    [
        _raw([str(uuid.uuid4())]),  # wrong arity
        _raw(["2026-01-01T00:00:00", str(uuid.uuid4())]),  # naive timestamp
        _raw(["yesterday", str(uuid.uuid4())]),
        _raw(["2026-01-01T00:00:00+00:00", "nope"]),
    ],
)
def test_bad_time_cursors(cursor: str) -> None:
    with pytest.raises(InvalidCursorError):
        decode_time_id_cursor(cursor)


def test_invitation_tokens_are_random_and_hashed() -> None:
    a, b = new_invitation_token(), new_invitation_token()
    assert a.value != b.value
    assert len(a.value) == 43
    assert invitation_token_digest(a.value) == a.digest
    assert a.value not in repr(a)  # never rendered
    for bad in ("", "short", "A" * 44, "A" * 42 + "!", None):
        with pytest.raises(InvalidOpaqueTokenError):
            invitation_token_digest(bad)  # type: ignore[arg-type]


def test_operator_login_falls_back_when_unavailable() -> None:
    with mock.patch("getpass.getuser", side_effect=OSError):
        assert cli._operator_login() == "unknown"
    with mock.patch("getpass.getuser", return_value="ops"):
        assert cli._operator_login() == "ops"
