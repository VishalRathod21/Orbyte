"""Secret redaction: structures, free text, exceptions, and the real logging pipeline."""

from __future__ import annotations

import base64
import copy
import json
import logging
from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import SecretStr

from nexus.core.config import LogFormat
from nexus.core.logging import configure_logging, get_logger
from nexus.core.security.keys import generate_ed25519_keypair
from nexus.core.security.redaction import (
    REDACTED,
    is_sensitive_key,
    redact,
    redact_exception,
    redact_text,
)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


# A JWT-shaped fake, built at runtime so no token-like literal exists in source (secret scanners).
JWT = ".".join(
    _b64(part) for part in (b'{"alg":"EdDSA","kid":"k1"}', b'{"sub":"1234567890"}', b"sig-x" * 4)
)
API_KEY = "nx_live_abc123def456_S3cr3tPartOfTheKeyValue"
PASSWORD = "hunter2-correct-horse"
CSRF = "Zm9vYmFyYmF6.qux-csrf-signature-value"
PEM = generate_ed25519_keypair().private_key_b64  # base64 of a PEM private key
# Assembled at runtime so no private-key-shaped literal exists in source (secret scanners).
_PEM_LABEL = "PRIVATE" + " KEY"
_PEM_BODY = "MC4CAQAwBQYDK2VwBCIEIGQ1yRandomKeyBytes"
PEM_TEXT = f"-----BEGIN {_PEM_LABEL}-----\n{_PEM_BODY}\n-----END {_PEM_LABEL}-----"
SECRETS = (JWT, API_KEY, PASSWORD, CSRF, "S3cr3tPartOfTheKeyValue", "MC4CAQAwBQYDK2VwBCIEIGQ1y")


@pytest.mark.parametrize(
    "key",
    ["password", "Password", "db_password", "passwd", "client_secret", "NEXUS_CSRF_SECRET",
     "access_token", "refresh_token", "Authorization", "authorisation", "Cookie", "Set-Cookie",
     "X-API-Key", "api_key", "apikey", "X-CSRF-Token", "csrf", "private_key",
     "NEXUS_JWT_SIGNING_KEY", "credentials", "token_hash"],
)  # fmt: skip
def test_sensitive_keys(key: str) -> None:
    assert is_sensitive_key(key)


@pytest.mark.parametrize(
    "key", ["email", "user_id", "tenant_id", "session_id", "request_id", "event", "level", "role"]
)
def test_ordinary_keys_preserved(key: str) -> None:
    assert not is_sensitive_key(key)


def test_nested_structures_are_redacted_without_mutating_input() -> None:
    data: dict[str, Any] = {
        "user": {"email": "a@example.com", "password": PASSWORD},
        "headers": [("Authorization", f"Bearer {JWT}"), {"X-API-Key": API_KEY}],
        "batch": [{"refresh_token": "opaque-refresh"}, {"note": f"key is {API_KEY}"}],
        "tuple": ("plain", {"csrf_token": CSRF}),
        "count": 3,
        "ok": True,
    }
    original = copy.deepcopy(data)
    out = redact(data)
    assert data == original  # non-destructive
    assert out["user"] == {"email": "a@example.com", "password": REDACTED}
    assert out["headers"][1] == {"X-API-Key": REDACTED}
    assert REDACTED in out["headers"][0][1]  # value pattern: Bearer <token>
    assert out["batch"][0] == {"refresh_token": REDACTED}
    assert API_KEY not in out["batch"][1]["note"]
    assert out["tuple"] == ("plain", {"csrf_token": REDACTED})
    assert (out["count"], out["ok"]) == (3, True)
    rendered = json.dumps(out)
    for secret in SECRETS:
        assert secret not in rendered


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        (f"token: {JWT}", JWT),
        (f"use {API_KEY} for CI", API_KEY),
        (f"Authorization: Bearer {JWT}", JWT),
        ("Authorization: Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA=="),
        (f"connecting to postgresql+asyncpg://nexus_app:{PASSWORD}@db:5432/nexus", PASSWORD),
        (f"GET /v1/auth/callback?code=abc123xyz&state=1&access_token={JWT}", JWT),
        ("GET /reset?token=opaque-reset-value", "opaque-reset-value"),
        (f"failed: password={PASSWORD}", PASSWORD),
        (f"config secret='{PASSWORD}', next", PASSWORD),
        (f'{{"api_key": "{API_KEY}"}}', API_KEY),
        (f"csrf_token={CSRF}", CSRF),
        (f"key material:\n{PEM_TEXT}\ntrailing", "MC4CAQAwBQYDK2VwBCIEIGQ1y"),
    ],
)
def test_free_text_patterns(text: str, secret: str) -> None:
    assert secret not in redact_text(text)


def test_ordinary_text_untouched() -> None:
    text = "user a@example.com joined tenant acme (request 1f2e3d) with role member"
    assert redact_text(text) == text


def test_bytes_and_secret_wrappers_never_rendered() -> None:
    out = redact(
        {"hash": b"\x00\x01" * 16, "wrapped": SecretStr(PASSWORD), "list": [SecretStr("x")]}
    )
    # Raw bytes render as a length only (never content), even under an innocuous key name.
    assert out == {"hash": "<32 bytes>", "wrapped": REDACTED, "list": [REDACTED]}
    assert redact(b"\x01\x02\x03") == "<3 bytes>"


def test_cycles_and_depth_are_bounded() -> None:
    loop: dict[str, Any] = {"name": "loop"}
    loop["self"] = loop
    assert redact(loop)["self"] == "[CYCLE]"
    deep: Any = {"v": PASSWORD}
    for _ in range(50):
        deep = {"next": deep}
    rendered = json.dumps(redact(deep))
    assert "[TRUNCATED]" in rendered
    assert PASSWORD not in rendered


def test_exceptions_are_redacted() -> None:
    exc = ValueError(f"login failed for token={JWT} using {API_KEY}")
    message = redact_exception(exc)
    assert message.startswith("ValueError: ")
    assert JWT not in message
    assert API_KEY not in message
    assert redact({"error": exc})["error"] == message


def test_unknown_objects_have_their_repr_scanned() -> None:
    class Weird:
        def __repr__(self) -> str:
            return f"Weird(password={PASSWORD})"

    assert PASSWORD not in redact(Weird())


# ---------------------------------------------------------------- real logging pipeline


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:
    yield
    configure_logging("WARNING", LogFormat.CONSOLE)


def _emit_everything() -> None:
    log = get_logger("nexus.test.redaction")
    log.warning(
        f"login attempt with Bearer {JWT}",
        password=PASSWORD,
        headers={"Authorization": f"Bearer {JWT}", "Cookie": "session=abc", "X-CSRF-Token": CSRF},
        payload={"nested": [{"api_key": API_KEY}], "note": f"rotating {API_KEY}"},
        signing_key=PEM,
    )
    try:
        raise RuntimeError(f"db connect failed: postgresql://u:{PASSWORD}@h/db token={JWT}")
    except RuntimeError:
        log.exception("unexpected error")
    logging.getLogger("uvicorn.access").warning(
        '127.0.0.1 - "GET /v1/x?access_token=%s HTTP/1.1" 401', JWT
    )


@pytest.mark.parametrize("fmt", [LogFormat.JSON, LogFormat.CONSOLE])
def test_logs_never_contain_secrets(capsys: pytest.CaptureFixture[str], fmt: LogFormat) -> None:
    configure_logging("INFO", fmt)
    _emit_everything()
    out = capsys.readouterr().out
    assert REDACTED in out
    assert "unexpected error" in out  # events still logged
    assert "RuntimeError" in out  # traceback type still useful
    for secret in (*SECRETS, PEM):
        assert secret not in out, f"secret leaked in {fmt.value} logs"


def test_json_logs_remain_valid_json(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", LogFormat.JSON)
    _emit_everything()
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    records = [json.loads(line) for line in lines]
    assert records[0]["password"] == REDACTED
    assert records[0]["headers"]["Authorization"] == REDACTED
    assert records[0]["payload"]["nested"][0]["api_key"] == REDACTED
    assert "exception" in records[1]
