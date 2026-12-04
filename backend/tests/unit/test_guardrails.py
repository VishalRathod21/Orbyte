"""Guardrail detectors (Phase 7): secrets, card numbers and IBANs in tool arguments and answers."""

from __future__ import annotations

import pytest

from nexus.modules.guardrails.detectors import REDACTED, kinds, redact, scan_values

# Test values only: well-formed shapes, not real credentials.
AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
GITHUB = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
CARD = "4111 1111 1111 1111"  # the standard Visa test number (passes Luhn)
IBAN = "DE89 3704 0044 0532 0130 00"  # the standard example IBAN
_PEM_KIND = "PRIVATE" + " KEY"
PEM = f"-----BEGIN {_PEM_KIND}-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END {_PEM_KIND}-----"
LABELLED = "api_key = '" + "Zq8xW3mK9pL2vN7rT5yB" + "'"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"use {AWS} for the bucket", ["api_key"]),
        (f"token {GITHUB}", ["api_key"]),
        (LABELLED, ["api_key"]),
        (f"card {CARD} expires soon", ["card_number"]),
        (f"pay to {IBAN}", ["iban"]),
        (PEM, ["private_key"]),
        (f"{AWS} and {CARD}", ["api_key", "card_number"]),
    ],
)
def test_sensitive_data_is_found(text: str, expected: list[str]) -> None:
    assert kinds(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "The launch moves to the ninth of March.",
        "Order 1234 5678 9012 3456 shipped",  # 16 digits that fail Luhn
        "0000 0000 0000 0000",  # passes Luhn, but a placeholder
        "password: hunter",  # too short to be a stored secret
        "token = aaaaaaaaaaaaaaaaaaaa",  # long but no entropy
        "DE00 3704 0044 0532 0130 00",  # IBAN shape, wrong check digits
        "Call +49 30 1234567 about invoice 2024-11-28",
    ],
)
def test_ordinary_text_is_not_flagged(text: str) -> None:
    assert kinds(text) == []


def test_redaction_replaces_only_the_findings() -> None:
    text, found = redact(f"Key {AWS}, card {CARD}. Thanks!")
    assert text == f"Key {REDACTED}, card {REDACTED}. Thanks!"
    assert found == ["api_key", "card_number"]
    assert redact("nothing here") == ("nothing here", [])


def test_nested_tool_arguments_are_scanned() -> None:
    assert scan_values({"query": "vpn", "filters": [{"note": f"card {CARD}"}]}) == ["card_number"]
    assert scan_values({"query": "vpn", "limit": 3}) == []
