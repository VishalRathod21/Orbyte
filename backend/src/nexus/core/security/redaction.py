"""Framework-independent secret redaction for logs, audit details and error output.

Two complementary mechanisms:

* **Key-based:** in mappings, values under sensitive keys (password, token, secret, authorization,
  cookie, api key, csrf, private/signing key, credential, ...) are replaced by ``[REDACTED]``,
  whatever their type or depth.
* **Value-based:** free text is scanned for credential-shaped substrings: JWTs, ``nx_live_`` API
  keys, ``Bearer``/``Basic`` credentials, PEM private-key blocks, passwords embedded in URLs,
  sensitive query parameters and ``key=value`` pairs. Matches are masked in place.

Redaction is **non-destructive**: inputs are never mutated; a redacted copy is returned. Cycles
and excessive depth are cut off, so redaction itself can never hang or crash logging.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, MutableMapping
from typing import Any, Final

REDACTED: Final = "[REDACTED]"
MAX_DEPTH: Final = 12
_MAX_SCAN_LENGTH: Final = 100_000

# Key names (normalized: lowercase, '-' -> '_'). Substring match so `x_api_key`, `refresh_token`,
# `db_password` and `set_cookie` are all caught. Over-redaction of a harmless key is acceptable;
# under-redaction is not.
_SENSITIVE_KEY_RE: Final = re.compile(
    r"pass(word|wd|phrase)?|secret|token|authori[sz]ation|cookie|api_?key|csrf|xsrf|"
    r"private_?key|signing_?key|credential|session_?key|\bdsn\b|connection_?string",
)

_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    # PEM private keys (any type), including multi-line blocks.
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.S
        ),
        REDACTED,
    ),
    # JWT / JWS compact serialization (header segment starts with base64url '{"').
    (re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b"), REDACTED),
    # Nexus API keys: nx_live_<prefix>_<secret>.
    (re.compile(r"\bnx_live_[A-Za-z0-9]+_[A-Za-z0-9_-]+"), REDACTED),
    # Authorization header credentials.
    (re.compile(r"(?i)\b(bearer|basic|apikey)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 " + REDACTED),
    # Passwords embedded in URLs: scheme://user:password@host
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^\s:/@]*:)[^\s@/]+@"), r"\1" + REDACTED + "@"),
    # Sensitive query parameters.
    (
        re.compile(
            r"(?i)([?&](?:access_token|refresh_token|id_token|token|api_?key|key|password|"
            r"secret|code|csrf_token)=)[^&#\s]+"
        ),
        r"\1" + REDACTED,
    ),
    # key=value / key: value pairs in free text (e.g. exception messages, connection strings).
    (
        re.compile(
            r"(?i)\b([a-z0-9_-]*(?:password|passwd|secret|token|api_?key|csrf|private_?key)"
            r"[a-z0-9_-]*)(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&\"']+)"
        ),
        r"\1\2" + REDACTED,
    ),
)


def is_sensitive_key(key: object) -> bool:
    if not isinstance(key, str):
        return False
    return bool(_SENSITIVE_KEY_RE.search(key.lower().replace("-", "_")))


def redact_text(text: str) -> str:
    """Mask credential-shaped substrings in free text."""
    if not isinstance(text, str) or not text:
        return text
    if len(text) > _MAX_SCAN_LENGTH:
        text = text[:_MAX_SCAN_LENGTH] + "...[TRUNCATED]"
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact(value: Any, *, max_depth: int = MAX_DEPTH) -> Any:
    """Return a redacted deep copy of ``value`` (dicts, lists, tuples, sets, scalars)."""
    return _redact(value, max_depth, set())


def _redact(value: Any, depth: int, seen: set[int]) -> Any:  # noqa: PLR0911 - type dispatch
    if isinstance(value, str):
        return redact_text(value)
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, bytes | bytearray | memoryview):
        return f"<{len(value)} bytes>"  # raw bytes may be hashes/keys: never render them
    if _is_secret_wrapper(value):
        return REDACTED
    if depth <= 0:
        return "[TRUNCATED]"
    marker = id(value)
    if marker in seen:
        return "[CYCLE]"
    if isinstance(value, Mapping):
        seen.add(marker)
        try:
            return {
                key: REDACTED if is_sensitive_key(key) else _redact(item, depth - 1, seen)
                for key, item in value.items()
            }
        finally:
            seen.discard(marker)
    if isinstance(value, list | tuple | set | frozenset):
        seen.add(marker)
        try:
            items = [_redact(item, depth - 1, seen) for item in value]
        finally:
            seen.discard(marker)
        return items if isinstance(value, list | set | frozenset) else tuple(items)
    if isinstance(value, BaseException):
        return redact_exception(value)
    # Unknown objects: their repr could contain anything, so scan it.
    return redact_text(repr(value))


def _is_secret_wrapper(value: Any) -> bool:
    # pydantic SecretStr / SecretBytes without importing pydantic here.
    return type(value).__name__ in {"SecretStr", "SecretBytes"} and hasattr(
        value, "get_secret_value"
    )


def redact_exception(exc: BaseException) -> str:
    """Safe one-line description of an exception: type name plus redacted message."""
    message = redact_text(str(exc))
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


def redact_event_dict(_logger: Any, _method: str, event_dict: MutableMapping[str, Any]) -> Any:
    """structlog processor: redact every field of a log event.

    Keys starting with ``_`` are structlog/stdlib plumbing (e.g. ``_record``) and pass through
    untouched. Run it after ``format_exc_info`` so tracebacks are redacted as text.
    """
    redacted: dict[str, Any] = {}
    for key, val in event_dict.items():
        if isinstance(key, str) and key.startswith("_"):
            redacted[key] = val
        elif key != "event" and is_sensitive_key(key):
            redacted[key] = REDACTED
        else:
            redacted[key] = _redact(val, MAX_DEPTH, set())
    return redacted
