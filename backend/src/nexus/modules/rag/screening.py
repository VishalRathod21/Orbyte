"""Query-time screening (task G2.8). The rules live in :mod:`nexus.modules.documents.screening`.

They moved there in G2.10 so that ingestion (in the documents module) and query-time screening (in
this module) run exactly the same code; this module re-exports them for the RAG pipeline.
"""

from __future__ import annotations

from nexus.modules.documents.screening import (
    FLAG_INSTRUCTIONS,
    FLAG_SUPERSEDED,
    WITHHELD,
    Screened,
    is_instruction_like,
    screen,
)

__all__ = [
    "FLAG_INSTRUCTIONS",
    "FLAG_SUPERSEDED",
    "WITHHELD",
    "Screened",
    "is_instruction_like",
    "screen",
]
