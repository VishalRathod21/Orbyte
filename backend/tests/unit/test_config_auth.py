"""M1 authentication settings: defaults, parsing and fail-fast validation."""

from __future__ import annotations

import base64
import json
import secrets

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pydantic import ValidationError

from nexus.core.security.keys import generate_ed25519_keypair
from tests.conftest import TEST_CSRF_SECRET, TEST_JWT_KEYPAIR, build_settings


def test_secure_defaults() -> None:
    s = build_settings()
    assert s.signup_enabled is False  # must be explicitly enabled (local .env does)
    assert s.auth_cookie_secure is True
    assert s.auth_allowed_origins == ()
    assert s.csrf_previous_secrets == ()
    assert s.jwt_previous_public_keys == {}
    assert (s.access_token_ttl_seconds, s.refresh_token_ttl_seconds) == (900, 604_800)
    assert s.session_max_age_seconds == 2_592_000


def test_secrets_never_rendered() -> None:
    s = build_settings()
    rendered = repr(s) + str(s.model_dump())
    assert TEST_CSRF_SECRET not in rendered
    assert TEST_JWT_KEYPAIR.private_key_b64 not in rendered


def test_origins_parsed_from_comma_separated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    s = build_settings(auth_allowed_origins="http://localhost:3000, https://app.example.com")
    assert s.auth_allowed_origins == ("http://localhost:3000", "https://app.example.com")


@pytest.mark.parametrize(
    "origin", ["localhost:3000", "http://x.com/path", "ftp://x.com", "https://x.com/", "*"]
)
def test_invalid_origins_rejected(origin: str) -> None:
    with pytest.raises(ValidationError, match="invalid origin"):
        build_settings(auth_allowed_origins=origin)


def test_deployed_requires_secure_cookies_and_https_origins() -> None:
    base = {"env": "production", "log_format": "json"}
    with pytest.raises(ValidationError, match="COOKIE_SECURE"):
        build_settings(**base, auth_cookie_secure=False)
    with pytest.raises(ValidationError, match="https"):
        build_settings(**base, auth_allowed_origins="http://app.example.com")
    ok = build_settings(**base, auth_allowed_origins="https://app.example.com")
    assert ok.auth_cookie_secure is True
    assert ok.signup_enabled is False


def test_local_may_disable_secure_cookie_for_plain_http_tools() -> None:
    assert build_settings(env="local", auth_cookie_secure=False).auth_cookie_secure is False


def test_csrf_secret_minimum_length_without_echoing_value() -> None:
    weak = "short-secret-value"
    with pytest.raises(ValidationError) as exc:
        build_settings(csrf_secret=weak)
    assert "at least 32 bytes" in str(exc.value)
    assert weak not in str(exc.value)


def test_csrf_previous_secrets_parsed_and_validated() -> None:
    old1, old2 = secrets.token_urlsafe(40), secrets.token_urlsafe(40)
    s = build_settings(csrf_previous_secrets=f"{old1},{old2}")
    assert [p.get_secret_value() for p in s.csrf_previous_secrets] == [old1, old2]
    with pytest.raises(ValidationError, match="must be >= 32 bytes"):
        build_settings(csrf_previous_secrets="too-short")
    with pytest.raises(ValidationError, match="must not contain the current secret"):
        build_settings(csrf_previous_secrets=TEST_CSRF_SECRET)
    with pytest.raises(ValidationError, match="at most 5"):
        build_settings(csrf_previous_secrets=",".join(secrets.token_urlsafe(40) for _ in range(6)))


def test_jwt_signing_key_must_be_valid_base64_ed25519() -> None:
    with pytest.raises(ValidationError, match="not valid base64"):
        build_settings(jwt_signing_key="%%%not-base64%%%")
    with pytest.raises(ValidationError, match="PKCS#8 PEM"):
        build_settings(jwt_signing_key=base64.b64encode(b"garbage").decode())
    ec_pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    with pytest.raises(ValidationError, match="must be an Ed25519 key"):
        build_settings(jwt_signing_key=base64.b64encode(ec_pem).decode())


@pytest.mark.parametrize("kid", ["", "has space", "x" * 65, "semi;colon"])
def test_invalid_kid_rejected(kid: str) -> None:
    with pytest.raises(ValidationError, match="key id"):
        build_settings(jwt_key_id=kid)


def test_previous_public_keys_json() -> None:
    previous = generate_ed25519_keypair(kid="old-k0")
    s = build_settings(jwt_previous_public_keys=json.dumps({"old-k0": previous.public_key_b64}))
    assert set(s.jwt_previous_public_keys) == {"old-k0"}
    assert build_settings(jwt_previous_public_keys="").jwt_previous_public_keys == {}
    with pytest.raises(ValidationError, match="JSON object"):
        build_settings(jwt_previous_public_keys="{not json")
    with pytest.raises(ValidationError, match="public key"):
        build_settings(jwt_previous_public_keys=json.dumps({"old": "bm90LWEta2V5"}))
    with pytest.raises(ValidationError, match="active key id"):
        build_settings(
            jwt_previous_public_keys=json.dumps({TEST_JWT_KEYPAIR.kid: previous.public_key_b64})
        )


def test_private_key_is_not_accepted_as_previous_public_key() -> None:
    other = generate_ed25519_keypair(kid="old-k1")
    with pytest.raises(ValidationError, match="public key"):
        build_settings(jwt_previous_public_keys=json.dumps({"old-k1": other.private_key_b64}))


def test_ttl_relationships() -> None:
    with pytest.raises(ValidationError, match="refresh token TTL must exceed"):
        build_settings(access_token_ttl_seconds=900, refresh_token_ttl_seconds=600)
    with pytest.raises(ValidationError, match="session max age"):
        build_settings(refresh_token_ttl_seconds=604_800, session_max_age_seconds=86_400)
    with pytest.raises(ValidationError):
        build_settings(access_token_ttl_seconds=30)  # below 60s floor
