"""Deterministic detectors for data that must not leave in a tool call or an answer (Phase 7).

Pattern rules, not a model, so their behaviour is predictable and testable. They find:

* ``private_key``: PEM private key blocks;
* ``api_key``: well-known credential formats (cloud keys, provider keys, bearer JWTs) and
  long high-entropy tokens introduced by a key-like word (``api_key=...``, ``token: ...``);
* ``card_number``: 13-19 digit payment card numbers that pass the Luhn check;
* ``iban``: IBANs whose check digits are valid (mod 97).

Each finding has a kind and a span; callers decide whether to refuse (tool arguments) or redact
(answers). The detector never logs or returns the matched text itself.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final

REDACTED: Final = "[REDACTED]"

_PRIVATE_KEY: Final = re.compile(
    r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----.*?(?:-----END (?:[A-Z]+ )?PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_KNOWN_KEYS: Final = re.compile(
    r"\b(?:AKIA[0-9A-Z]{16}"  # AWS access key id
    r"|gh[pousr]_[A-Za-z0-9]{36,}"  # GitHub tokens
    r"|sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}"  # OpenAI / Anthropic style keys
    r"|gsk_[A-Za-z0-9]{20,}"  # Groq
    r"|AIza[0-9A-Za-z_-]{35}"  # Google API key
    r"|xox[abprs]-[A-Za-z0-9-]{10,}"  # Slack
    r"|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})"  # JWT
)
_LABELLED_SECRET: Final = re.compile(
    r"(?i)\b(?:api[_-]?key|secret|token|password|passwd|access[_-]?key)\b\s*[:=]\s*"
    r"['\"]?([A-Za-z0-9+/_.=-]{16,})"
)
_CARD: Final = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")
_IBAN: Final = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b")


@dataclass(frozen=True, slots=True)
class Finding:
    kind: str
    start: int
    end: int


def _entropy(text: str) -> float:
    counts = Counter(text)
    return -sum(c / len(text) * math.log2(c / len(text)) for c in counts.values())


def _luhn(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _iban_valid(raw: str) -> bool:
    iban = raw.replace(" ", "")
    if not 15 <= len(iban) <= 34:
        return False
    moved = iban[4:] + iban[:4]
    numeric = "".join(str(int(ch, 36)) for ch in moved)
    return int(numeric) % 97 == 1


def find(text: str) -> list[Finding]:
    found: list[Finding] = []
    for match in _PRIVATE_KEY.finditer(text):
        found.append(Finding("private_key", match.start(), match.end()))
    for match in _KNOWN_KEYS.finditer(text):
        found.append(Finding("api_key", match.start(), match.end()))
    for match in _LABELLED_SECRET.finditer(text):
        value = match.group(1)
        if _entropy(value) >= 3.0:
            found.append(Finding("api_key", match.start(1), match.end(1)))
    for match in _CARD.finditer(text):
        digits = re.sub(r"\D", "", match.group(0))
        if 13 <= len(digits) <= 19 and _luhn(digits) and len(set(digits)) > 1:
            found.append(Finding("card_number", match.start(), match.end()))
    for match in _IBAN.finditer(text):
        if _iban_valid(match.group(0)):
            found.append(Finding("iban", match.start(), match.end()))
    return _merge(found)


def _merge(found: Iterable[Finding]) -> list[Finding]:
    merged: list[Finding] = []
    for item in sorted(found, key=lambda f: (f.start, -f.end)):
        if merged and item.start < merged[-1].end:
            last = merged[-1]
            merged[-1] = Finding(last.kind, last.start, max(last.end, item.end))
        else:
            merged.append(item)
    return merged


def kinds(text: str) -> list[str]:
    """The kinds found in ``text``, sorted and unique (safe to log and store)."""
    return sorted({f.kind for f in find(text)})


def redact(text: str) -> tuple[str, list[str]]:
    """``text`` with every finding replaced by ``[REDACTED]``, and the kinds found."""
    findings = find(text)
    if not findings:
        return text, []
    out, cursor = [], 0
    for item in findings:
        out.append(text[cursor : item.start])
        out.append(REDACTED)
        cursor = item.end
    out.append(text[cursor:])
    return "".join(out), sorted({f.kind for f in findings})


def scan_values(value: object) -> list[str]:
    """Kinds found anywhere in a JSON-like value (tool arguments)."""
    found: set[str] = set()
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            found.update(kinds(item))
        elif isinstance(item, dict):
            stack.extend(item.values())
            stack.extend(k for k in item if isinstance(k, str))
        elif isinstance(item, list):
            stack.extend(item)
    return sorted(found)
