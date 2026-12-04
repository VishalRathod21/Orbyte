from __future__ import annotations

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from nexus.core.security.keys import (
    KeyFormatError,
    generate_ed25519_keypair,
    load_ed25519_private_key,
    load_ed25519_public_key,
)


def test_generated_keypair_roundtrips_and_signs() -> None:
    pair = generate_ed25519_keypair()
    private = load_ed25519_private_key(pair.private_key_b64)
    public = load_ed25519_public_key(pair.public_key_b64)
    assert isinstance(private, Ed25519PrivateKey)
    assert isinstance(public, Ed25519PublicKey)
    public.verify(private.sign(b"payload"), b"payload")  # raises if mismatched
    assert pair.kid.startswith("k-")


def test_generated_kids_are_unique() -> None:
    assert generate_ed25519_keypair().kid != generate_ed25519_keypair().kid


def test_repr_never_contains_private_key() -> None:
    pair = generate_ed25519_keypair()
    assert pair.private_key_b64 not in repr(pair)
    assert "<redacted>" in repr(pair)


def test_public_key_rejected_as_private_and_vice_versa() -> None:
    pair = generate_ed25519_keypair()
    with pytest.raises(KeyFormatError):
        load_ed25519_private_key(pair.public_key_b64)
    with pytest.raises(KeyFormatError):
        load_ed25519_public_key(pair.private_key_b64)


def test_error_messages_do_not_echo_key_material() -> None:
    bogus = "QUJDREVGR0hJSktMTU5PUA=="
    with pytest.raises(KeyFormatError) as exc:
        load_ed25519_private_key(bogus)
    assert bogus not in str(exc.value)
