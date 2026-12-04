"""Opaque keyset-pagination cursors (plan §18.10: ``?limit=&cursor=``).

A cursor is the URL-safe base64 of a small JSON array: the sort key of the last row returned.
Cursors are not signed. They carry no authority: every page query still runs under the
caller's tenant context (RLS + explicit tenant filters), so a forged cursor can only skip rows the
caller could already see. Malformed cursors raise :class:`InvalidCursorError` (HTTP 422).
"""

from __future__ import annotations

import base64
import binascii
import json
import uuid
from datetime import datetime
from typing import Final

MAX_CURSOR_LENGTH: Final = 256
DEFAULT_PAGE_SIZE: Final = 50
MAX_PAGE_SIZE: Final = 100


class InvalidCursorError(ValueError):
    """The cursor is not one this API issued."""


def encode_cursor(*parts: str) -> str:
    raw = json.dumps(list(parts), separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode(cursor: str, size: int) -> list[str]:
    if not isinstance(cursor, str) or not cursor or len(cursor) > MAX_CURSOR_LENGTH:
        raise InvalidCursorError("invalid cursor")
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        parts = json.loads(raw)
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise InvalidCursorError("invalid cursor") from None
    if (
        not isinstance(parts, list)
        or len(parts) != size
        or not all(isinstance(p, str) for p in parts)
    ):
        raise InvalidCursorError("invalid cursor")
    return parts


def decode_id_cursor(cursor: str) -> uuid.UUID:
    """Cursor over a UUIDv7 primary key (creation order)."""
    (value,) = _decode(cursor, 1)
    try:
        return uuid.UUID(value)
    except ValueError:
        raise InvalidCursorError("invalid cursor") from None


def decode_time_id_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    """Cursor over ``(timestamptz, id)``, for append-only logs sorted newest first."""
    stamp, value = _decode(cursor, 2)
    try:
        when = datetime.fromisoformat(stamp)
        ident = uuid.UUID(value)
    except ValueError:
        raise InvalidCursorError("invalid cursor") from None
    if when.tzinfo is None:
        raise InvalidCursorError("invalid cursor")
    return when, ident
