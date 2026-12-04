from __future__ import annotations

import base64
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from nexus.core.security.keys import KeyFormatError, generate_ed25519_keypair
from nexus.core.security.tokens import (
    AccessTokenClaims,
    AccessTokenCodec,
    JwtKeyring,
    TokenErrorReason,
    TokenVerificationError,
)
from tests.conftest import TEST_JWT_KEYPAIR, build_settings

ISS, AUD = "nexus", "nexus-api"


def claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    base = {"iss": ISS, "aud": AUD, "sub": str(uuid.uuid4()), "jti": str(uuid.uuid4()),
            "iat": now, "nbf": now, "exp": now + 900, "tid": str(uuid.uuid4()),
            "sid": str(uuid.uuid4())}  # fmt: skip
    base.update(overrides)
    return {k: v for k, v in base.items() if v is not None}


@pytest.fixture
def key_a() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


@pytest.fixture
def ring(key_a: Ed25519PrivateKey) -> JwtKeyring:
    return JwtKeyring(active_kid="kid-a", active_private_key=key_a)


def reason(ring: JwtKeyring, token: Any) -> TokenErrorReason:
    with pytest.raises(TokenVerificationError) as exc:
        ring.verify(token, audience=AUD, issuer=ISS)
    if isinstance(token, str) and token:
        assert token not in str(exc.value)  # errors never echo the token
    return exc.value.reason


def raw_token(header: dict[str, Any], payload: dict[str, Any], key: Ed25519PrivateKey) -> str:
    """Hand-built EdDSA JWS (PyJWT refuses to emit some malformed headers itself)."""

    def b64(data: bytes) -> bytes:
        return base64.urlsafe_b64encode(data).rstrip(b"=")

    signing_input = b64(json.dumps(header).encode()) + b"." + b64(json.dumps(payload).encode())
    return (signing_input + b"." + b64(key.sign(signing_input))).decode()


# ---------------------------------------------------------------- happy path


def test_sign_and_verify_roundtrip(ring: JwtKeyring) -> None:
    payload = claims()
    token = ring.sign(payload)
    header = jwt.get_unverified_header(token)
    assert header == {"alg": "EdDSA", "kid": "kid-a", "typ": "JWT"}
    assert ring.verify(token, audience=AUD, issuer=ISS) == payload


def test_access_token_codec_roundtrip_carries_no_permissions() -> None:
    codec = AccessTokenCodec.from_settings(build_settings())
    original = AccessTokenClaims.new(
        user_id=uuid.uuid4(), tenant_id=uuid.uuid4(), session_id=uuid.uuid4(), ttl_seconds=900
    )
    token = codec.encode(original)
    assert codec.decode(token) == original
    payload = jwt.decode(token, options={"verify_signature": False})
    assert set(payload) == {"iss", "aud", "sub", "tid", "sid", "jti", "iat", "nbf", "exp"}
    assert jwt.get_unverified_header(token)["kid"] == TEST_JWT_KEYPAIR.kid


def test_sign_requires_all_claims(ring: JwtKeyring) -> None:
    with pytest.raises(ValueError, match="missing required claims"):
        ring.sign(claims(jti=None))


# ---------------------------------------------------------------- time claims


def test_expired_rejected_and_leeway_honoured(ring: JwtKeyring) -> None:
    now = int(time.time())
    assert reason(ring, ring.sign(claims(exp=now - 120))) is TokenErrorReason.EXPIRED
    ring.verify(ring.sign(claims(exp=now - 10)), audience=AUD, issuer=ISS)  # within 30s leeway


def test_not_yet_valid_rejected(ring: JwtKeyring) -> None:
    future = int(time.time()) + 600
    assert reason(ring, ring.sign(claims(nbf=future))) is TokenErrorReason.NOT_YET_VALID


@pytest.mark.parametrize(("field", "value"), [("aud", "other-api"), ("iss", "evil-issuer")])
def test_wrong_audience_or_issuer_rejected(ring: JwtKeyring, field: str, value: str) -> None:
    assert reason(ring, ring.sign(claims(**{field: value}))) is TokenErrorReason.INVALID_CLAIMS


def test_missing_required_claim_rejected(ring: JwtKeyring, key_a: Ed25519PrivateKey) -> None:
    token = jwt.encode(claims(jti=None), key_a, algorithm="EdDSA", headers={"kid": "kid-a"})
    assert reason(ring, token) is TokenErrorReason.INVALID_CLAIMS


# ---------------------------------------------------------------- algorithm / key attacks


def test_alg_none_rejected(ring: JwtKeyring) -> None:
    # The attack: an unsigned token. PyJWT's typing requires a key, hence the ignore.
    token = jwt.encode(claims(), None, algorithm="none", headers={"kid": "kid-a"})  # type: ignore[arg-type]
    assert reason(ring, token) is TokenErrorReason.UNSUPPORTED_ALGORITHM


def test_hs256_key_confusion_rejected(ring: JwtKeyring, key_a: Ed25519PrivateKey) -> None:
    public_pem = key_a.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    header = base64.urlsafe_b64encode(
        json.dumps({"alg": "HS256", "kid": "kid-a", "typ": "JWT"}).encode()
    ).rstrip(b"=")
    body = base64.urlsafe_b64encode(json.dumps(claims()).encode()).rstrip(b"=")
    import hashlib
    import hmac

    sig = hmac.new(public_pem, header + b"." + body, hashlib.sha256).digest()
    token = b".".join([header, body, base64.urlsafe_b64encode(sig).rstrip(b"=")]).decode()
    assert reason(ring, token) is TokenErrorReason.UNSUPPORTED_ALGORITHM


def test_other_asymmetric_algorithm_rejected(ring: JwtKeyring) -> None:
    ec_key = ec.generate_private_key(ec.SECP256R1())
    token = jwt.encode(claims(), ec_key, algorithm="ES256", headers={"kid": "kid-a"})
    assert reason(ring, token) is TokenErrorReason.UNSUPPORTED_ALGORITHM


def test_wrong_key_with_valid_kid_rejected(ring: JwtKeyring) -> None:
    impostor = Ed25519PrivateKey.generate()
    token = jwt.encode(claims(), impostor, algorithm="EdDSA", headers={"kid": "kid-a"})
    assert reason(ring, token) is TokenErrorReason.INVALID_SIGNATURE


_B64URL = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def _b64d(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def _b64e(raw: bytes) -> str:
    """Canonical base64url without padding (exactly how JWS segments are produced)."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _split(ring: JwtKeyring) -> tuple[str, str, str]:
    header, body, sig = ring.sign(claims()).split(".")
    return header, body, sig


def test_tampered_payload_rejected(ring: JwtKeyring) -> None:
    header, body, sig = _split(ring)
    forged = json.loads(_b64d(body))
    forged["tid"] = str(uuid.uuid4())  # try to switch tenant
    forged_body = _b64e(json.dumps(forged).encode())  # canonical, syntactically valid
    assert reason(ring, f"{header}.{forged_body}.{sig}") is TokenErrorReason.INVALID_SIGNATURE


def test_tampered_signature_rejected(ring: JwtKeyring) -> None:
    """Syntactically valid (canonical base64url, 64 bytes) but cryptographically wrong
    signatures are INVALID_SIGNATURE, whatever bytes the real signature happens to contain."""
    header, body, sig = _split(ring)
    raw = _b64d(sig)
    assert len(raw) == 64
    assert _b64e(raw) == sig  # the issued signature is canonical
    for index in (0, 31, 32, 63):  # R half, S half, and S's high byte
        flipped = bytearray(raw)
        flipped[index] ^= 0x01
        tampered = _b64e(bytes(flipped))
        assert reason(ring, f"{header}.{body}.{tampered}") is TokenErrorReason.INVALID_SIGNATURE
    zeros = _b64e(bytes(64))
    assert reason(ring, f"{header}.{body}.{zeros}") is TokenErrorReason.INVALID_SIGNATURE


def test_malformed_signature_encoding_is_malformed(ring: JwtKeyring) -> None:
    """Encoding errors are MALFORMED (rejected before any cryptography), including a
    non-canonical re-encoding of the *genuine* signature: no malleability via base64."""
    header, body, sig = _split(ring)
    last = _B64URL.index(sig[-1])
    assert last & 0b1111 == 0  # 64 bytes: the final character carries 4 zero padding bits
    non_canonical = sig[:-1] + _B64URL[last | 0b0001]
    assert _b64d(non_canonical) == _b64d(sig)  # same bytes, different encoding
    for bad in (
        non_canonical,
        sig[:-1] + "!",  # outside the base64url alphabet
        sig[:-1],  # length = 1 (mod 4): not decodable
        sig + "===",  # excess padding
    ):
        assert reason(ring, f"{header}.{body}.{bad}") is TokenErrorReason.MALFORMED, bad


@pytest.mark.parametrize("headers", [{"kid": "unknown"}, {}])
def test_unknown_or_missing_kid_rejected(
    ring: JwtKeyring, key_a: Ed25519PrivateKey, headers: dict[str, Any]
) -> None:
    token = jwt.encode(claims(), key_a, algorithm="EdDSA", headers=headers or None)
    if not headers:
        assert "kid" not in jwt.get_unverified_header(token)
    assert reason(ring, token) is TokenErrorReason.UNKNOWN_KEY


def test_non_string_kid_rejected(ring: JwtKeyring, key_a: Ed25519PrivateKey) -> None:
    token = raw_token({"alg": "EdDSA", "kid": 123}, claims(), key_a)
    assert reason(ring, token) in {TokenErrorReason.MALFORMED, TokenErrorReason.UNKNOWN_KEY}


@pytest.mark.parametrize(
    "extra",
    [{"jku": "https://evil.example/jwks"}, {"x5u": "https://evil.example/cert"},
     {"jwk": {"kty": "OKP"}}, {"x5c": ["MIIB"]}],
)  # fmt: skip
def test_key_injection_headers_rejected(
    ring: JwtKeyring, key_a: Ed25519PrivateKey, extra: dict[str, Any]
) -> None:
    token = jwt.encode(claims(), key_a, algorithm="EdDSA", headers={"kid": "kid-a", **extra})
    assert reason(ring, token) is TokenErrorReason.FORBIDDEN_HEADER


def test_crit_header_rejected(ring: JwtKeyring, key_a: Ed25519PrivateKey) -> None:
    """``crit`` lists extensions the verifier must understand; we support none, so refuse."""
    token = raw_token({"alg": "EdDSA", "kid": "kid-a", "crit": ["exp"]}, claims(), key_a)
    assert reason(ring, token) in {TokenErrorReason.FORBIDDEN_HEADER, TokenErrorReason.MALFORMED}


@pytest.mark.parametrize("token", ["", "abc", "a.b.c", "x" * 5000, None, 42])
def test_malformed_tokens_rejected(ring: JwtKeyring, token: Any) -> None:
    assert reason(ring, token) is TokenErrorReason.MALFORMED


def test_error_never_contains_the_token(ring: JwtKeyring) -> None:
    token = ring.sign(claims(exp=int(time.time()) - 3600))
    with pytest.raises(TokenVerificationError) as exc:
        ring.verify(token, audience=AUD, issuer=ISS)
    assert token not in str(exc.value)
    assert token.split(".")[2] not in repr(exc.value)


def test_typed_claims_reject_non_uuid_subject(ring: JwtKeyring) -> None:
    raw = ring.verify(ring.sign(claims(sub="not-a-uuid")), audience=AUD, issuer=ISS)
    with pytest.raises(TokenVerificationError) as exc:
        AccessTokenClaims.from_claims(raw)
    assert exc.value.reason is TokenErrorReason.INVALID_CLAIMS


# ---------------------------------------------------------------- rotation / keyring


def test_rotation_previous_key_accepted_until_removed(key_a: Ed25519PrivateKey) -> None:
    old_ring = JwtKeyring(active_kid="kid-a", active_private_key=key_a)
    token_from_a = old_ring.sign(claims())
    key_b = Ed25519PrivateKey.generate()
    rotated = JwtKeyring(
        active_kid="kid-b", active_private_key=key_b,
        previous_public_keys={"kid-a": key_a.public_key()},
    )  # fmt: skip
    rotated.verify(token_from_a, audience=AUD, issuer=ISS)  # still accepted during the window
    token_from_b = rotated.sign(claims())
    assert jwt.get_unverified_header(token_from_b)["kid"] == "kid-b"  # new tokens: current key
    after = JwtKeyring(active_kid="kid-b", active_private_key=key_b)
    after.verify(token_from_b, audience=AUD, issuer=ISS)
    assert reason(after, token_from_a) is TokenErrorReason.UNKNOWN_KEY  # window closed


def test_keyring_from_settings_with_previous_keys() -> None:
    previous = generate_ed25519_keypair(kid="old-k")
    ring = JwtKeyring.from_settings(
        build_settings(jwt_previous_public_keys=json.dumps({"old-k": previous.public_key_b64}))
    )
    assert ring.active_kid == TEST_JWT_KEYPAIR.kid
    assert ring.verification_kids == {TEST_JWT_KEYPAIR.kid, "old-k"}


def test_keyring_rejects_inappropriate_configuration(key_a: Ed25519PrivateKey) -> None:
    with pytest.raises(ValueError, match="active key id"):
        JwtKeyring(active_kid="k", active_private_key=key_a,
                   previous_public_keys={"k": key_a.public_key()})  # fmt: skip
    with pytest.raises(TypeError):
        JwtKeyring(active_kid="k", active_private_key=ec.generate_private_key(ec.SECP256R1()))  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        JwtKeyring(active_kid="k", active_private_key=key_a,
                   previous_public_keys={"old": key_a})  # type: ignore[dict-item]  # fmt: skip
    with pytest.raises(KeyFormatError):
        JwtKeyring(active_kid="bad kid!", active_private_key=key_a)


def test_jwks_exposes_only_public_material(key_a: Ed25519PrivateKey) -> None:
    previous = Ed25519PrivateKey.generate()
    ring = JwtKeyring(active_kid="kid-a", active_private_key=key_a,
                      previous_public_keys={"kid-0": previous.public_key()})  # fmt: skip
    doc = ring.jwks()
    assert [k["kid"] for k in doc["keys"]] == ["kid-0", "kid-a"]
    for jwk in doc["keys"]:
        assert set(jwk) == {"kty", "crv", "x", "kid", "use", "alg"}  # no "d" (private part)
        assert (jwk["kty"], jwk["crv"], jwk["alg"], jwk["use"]) == (
            "OKP",
            "Ed25519",
            "EdDSA",
            "sig",
        )
    raw_a = key_a.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    x_a = next(k["x"] for k in doc["keys"] if k["kid"] == "kid-a")
    assert base64.urlsafe_b64decode(x_a + "=") == raw_a


def test_keyring_repr_has_no_key_material(ring: JwtKeyring, key_a: Ed25519PrivateKey) -> None:
    raw = key_a.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                              serialization.NoEncryption())  # fmt: skip
    assert raw.hex() not in repr(ring)
    assert "kid-a" in repr(ring)


def test_access_claims_expiry_from_ttl() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    c = AccessTokenClaims.new(user_id=uuid.uuid4(), tenant_id=uuid.uuid4(),
                              session_id=uuid.uuid4(), ttl_seconds=900, now=now)  # fmt: skip
    assert c.expires_at - c.issued_at == timedelta(seconds=900)
