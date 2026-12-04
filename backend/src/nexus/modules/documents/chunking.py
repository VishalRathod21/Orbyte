"""Deterministic text chunking (task G2.2).

The same text and parameters always give the same chunks, so a retried ingestion reproduces them
exactly. Sizes are in characters of the *normalized* text: a leading byte-order mark is removed and
every line ending becomes ``\\n``. A chunk's ``start``/``end`` index into that normalized text and
``text == normalized[start:end]`` always holds, which is what citations rely on.

Each chunk is at most ``size`` characters. A chunk ends at the last natural break inside its second
half, trying in order: a blank line, a line end, a sentence end, a clause break, a space. Only when
none exists is the text cut at exactly ``size`` characters. The next chunk starts ``overlap``
characters before the previous end, moved forward to the next word so it does not start mid-word.
Leading and trailing whitespace is trimmed from each chunk, and whitespace-only spans produce none.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

MIN_CHUNK_SIZE: Final = 200
MAX_CHUNK_SIZE: Final = 8000
_BREAKS: Final = ("\n\n", "\n", ". ", "! ", "? ", "; ", ", ", " ")


@dataclass(frozen=True, slots=True)
class Chunk:
    index: int
    start: int
    end: int
    text: str


def normalize(text: str) -> str:
    """Remove a leading BOM and make every line ending ``\\n``."""
    if text.startswith("﻿"):
        text = text[1:]
    return text.replace("\r\n", "\n").replace("\r", "\n")


def validate_parameters(size: int, overlap: int) -> None:
    if not MIN_CHUNK_SIZE <= size <= MAX_CHUNK_SIZE:
        raise ValueError(f"chunk size must be between {MIN_CHUNK_SIZE} and {MAX_CHUNK_SIZE}")
    if not 0 <= overlap <= size // 2:
        raise ValueError("chunk overlap must be between 0 and half the chunk size")


def _break_point(text: str, start: int, hard_end: int, size: int) -> int:
    floor = start + size // 2  # never end a chunk in its first half
    for separator in _BREAKS:
        found = text.rfind(separator, floor, hard_end)
        if found != -1:
            return found + len(separator)
    return hard_end


def chunk_text(text: str, *, size: int, overlap: int) -> list[Chunk]:
    """Split already-normalized text into ordered, overlapping chunks."""
    validate_parameters(size, overlap)
    length = len(text)
    chunks: list[Chunk] = []
    start = 0
    while start < length:
        while start < length and text[start].isspace():
            start += 1
        if start >= length:
            break
        hard_end = min(start + size, length)
        end = hard_end if hard_end == length else _break_point(text, start, hard_end, size)
        trimmed = end
        while trimmed > start and text[trimmed - 1].isspace():
            trimmed -= 1
        chunks.append(Chunk(len(chunks), start, trimmed, text[start:trimmed]))
        if end >= length:
            break
        next_start = max(end - overlap, start + 1)
        if 0 < next_start < end and not text[next_start - 1].isspace():
            # Inside a word: move to the next whitespace within the overlap, if there is one.
            for position in range(next_start, end):
                if text[position].isspace():
                    next_start = position
                    break
        start = next_start
    return chunks
