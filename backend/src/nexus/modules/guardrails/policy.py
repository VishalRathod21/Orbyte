"""Guardrail decisions used by the agent runtime (Phase 7, ADR-0046)."""

from __future__ import annotations

from typing import Any

from nexus.modules.guardrails.detectors import redact, scan_values


class SensitiveData(ValueError):  # noqa: N818 - a refusal, carries the reason code
    """Tool arguments contain data that must not leave (a secret, a card number, an IBAN)."""

    reason = "sensitive_data"

    def __init__(self, kinds: list[str]) -> None:
        super().__init__(f"sensitive data in tool arguments: {kinds}")
        self.kinds = kinds


def check_tool_arguments(arguments: Any) -> None:
    """Refuse arguments carrying secrets or payment data, whatever the tool."""
    found = scan_values(arguments)
    if found:
        raise SensitiveData(found)


def redact_answer(text: str) -> tuple[str, list[str]]:
    """The answer with secrets and payment data replaced, and what was found."""
    return redact(text)
