"""Deterministic check of an answer against the sources it cites (task G2.8).

Each answer sentence that carries ``[S#]`` labels is compared with the text the model was shown for
those sources (after screening, so withheld instructions never count as support). A sentence is
**unsupported** when fewer than half of its content words (three or more letters, not common
function words, numbers included) occur in the cited sources. Unsupported sentences are reported
with the answer so a reader knows what to check; the answer text is never changed.

Limits, stated plainly: this is lexical overlap, not understanding. A sentence that reuses the
source's words in a wrong combination ("allowed without approval") can pass, and a correct
paraphrase with different words can be flagged. It catches invented sentences and claims cited to
the wrong source; it does not prove faithfulness.

**Premise echoes (G3.5 B2).** With the question given, its *unsupported terms* are its specific
tokens (numbers, identifiers with digits, and capitalised names other than a sentence's first word)
that no source shown to the model contains (compared by a five-letter prefix, so "Leeds" matches
"Leeds-based"). Ordinary words are left out on purpose: a model often answers with the question's
own wording ("answered" for a source's "respond"), and flagging that would bury real problems. An
answer sentence, cited or not, that uses such a term without denying it ("the sources do not
mention a 2025 renewal" is fine) repeats an assumption the sources do not support and is reported
as unsupported. This is what let a model state a false premise as fact while the
sentence carried no citation and so was never checked. Same limits: lexical, no understanding.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from nexus.modules.rag.prompt import Source

# A cited sentence that negates ("never required") while its sources contain no such negation is
# flagged: lexical overlap alone cannot see a flipped polarity.
_NEGATIONS: Final = frozenset(
    {"never", "not", "no", "none", "without", "cannot", "nobody", "nothing"}
)
MIN_CONTENT_WORDS: Final = 3
SUPPORT_THRESHOLD: Final = 0.5
_LABEL_RE: Final = re.compile(r"\[(S\d{1,3})\]")
_WORD_RE: Final = re.compile(r"[a-z0-9]+")
_SENTENCES: Final = re.compile(r"(?<=[.!?])\s+|\n+")
_PREFIX: Final = 5
_TOKEN: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")
_QUESTION_WORDS: Final = frozenset(
    {"who", "what", "when", "where", "which", "why", "how", "does", "did", "is", "are", "was",
     "can", "could", "should", "will", "would", "do", "has", "have", "the", "a", "an", "i"}
)  # fmt: skip
# "The sources do not mention X" negates a statement about the sources, not a fact: it is the
# pushback prompt v6 asks for and is never a polarity flip.
_ABOUT_SOURCES: Final = re.compile(
    r"\b(?:sources?|documents?|context|text)\s+(?:do|does|did)\s*(?:not|n't)\s+(?:mention|say|"
    r"state|confirm|specify|contain|include|support|cover)\b|\bnot\s+(?:mentioned|stated|"
    r"confirmed|specified|supported)\s+(?:in|by)\s+the\s+(?:sources?|documents?)\b",
    re.IGNORECASE,
)
# A sentence that denies or questions the premise is pushback, not an echo.
_PUSHBACK: Final = frozenset(
    {"not", "no", "never", "none", "neither", "nor", "without", "cannot", "unclear", "unknown",
     "nothing", "only", "instead", "however", "rather", "incorrect", "mention", "mentions",
     "confirm", "confirms", "specify", "specifies", "state", "say", "says"}
)  # fmt: skip
# Words a question shares with almost any answer without asserting anything.
_GENERIC: Final = frozenset(
    {"policy", "policies", "company", "process", "procedure", "rule", "rules", "team", "staff",
     "people", "person", "information", "details", "currently", "today", "please", "tell", "know"}
)  # fmt: skip
_STOPWORDS: Final = frozenset(
    [
        "the",
        "and",
        "for",
        "are",
        "was",
        "were",
        "with",
        "that",
        "this",
        "from",
        "have",
        "has",
        "had",
        "not",
        "but",
        "all",
        "any",
        "can",
        "may",
        "must",
        "will",
        "would",
        "should",
        "could",
        "their",
        "there",
        "they",
        "them",
        "then",
        "than",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "whose",
        "what",
        "into",
        "onto",
        "upon",
        "about",
        "above",
        "below",
        "after",
        "before",
        "over",
        "under",
        "again",
        "also",
        "each",
        "other",
        "some",
        "such",
        "only",
        "own",
        "same",
        "very",
        "just",
        "more",
        "most",
        "less",
        "least",
        "does",
        "did",
        "doing",
        "done",
        "been",
        "being",
        "its",
        "it's",
        "our",
        "out",
        "your",
        "you",
        "his",
        "her",
        "she",
        "him",
        "how",
        "why",
        "per",
        "one",
        "two",
        "yes",
        "source",
        "sources",
        "states",
        "stated",
        "says",
        "said",
        "according",
        "document",
        "documents",
    ]
)


@dataclass(frozen=True, slots=True)
class Validation:
    checked: int  # cited sentences with enough content words to judge
    unsupported: tuple[str, ...]


def _negations(text: str) -> set[str]:
    return {w for w in _WORD_RE.findall(text.lower().replace("n't", " not")) if w in _NEGATIONS}


def _words(text: str) -> set[str]:
    return {w for w in _WORD_RE.findall(text.lower()) if len(w) >= 3 and w not in _STOPWORDS}


def _specific(question: str) -> set[str]:
    """Numbers, tokens with digits and capitalised names (not a sentence's first word)."""
    found: set[str] = set()
    for sentence in _SENTENCES.split(question):
        for position, token in enumerate(_TOKEN.findall(sentence)):
            lower = token.lower()
            if lower in _QUESTION_WORDS or lower in _GENERIC:
                continue
            if any(ch.isdigit() for ch in token) or (position > 0 and token[0].isupper()):
                found.add(lower)
    return found


def unsupported_terms(question: str, sources: Sequence[Source]) -> frozenset[str]:
    """The question's specific tokens that no source shown to the model contains (G3.5 B2)."""
    shown = " ".join(s.screened.text.lower() for s in sources)
    prefixes = {w[:_PREFIX] for w in _WORD_RE.findall(shown)}
    return frozenset(
        t
        for t in _specific(question)
        if t.replace("-", "")[:_PREFIX] not in prefixes and t not in shown
    )


def _echoes(sentence: str, terms: frozenset[str]) -> bool:
    words = set(_WORD_RE.findall(sentence.lower().replace("n't", " not")))
    if words & _PUSHBACK:
        return False
    lowered = sentence.lower()
    return any(t in lowered for t in terms)


def validate(answer: str, sources: Sequence[Source], *, question: str | None = None) -> Validation:
    shown = {s.label: _words(s.screened.text) for s in sources}
    negated = {s.label: _negations(s.screened.text) for s in sources}
    premise = unsupported_terms(question, sources) if question else frozenset[str]()
    checked = 0
    unsupported: list[str] = []
    for sentence in _SENTENCES.split(answer):
        labels = [label for label in _LABEL_RE.findall(sentence) if label in shown]
        if premise and _echoes(_LABEL_RE.sub(" ", sentence), premise):
            checked += 1
            unsupported.append(sentence.strip())  # repeats an assumption no source supports
            continue
        if not labels:
            continue  # uncited sentences are counted elsewhere (citation checks)
        words = _words(_LABEL_RE.sub(" ", sentence))
        if len(words) < MIN_CONTENT_WORDS:
            continue
        checked += 1
        evidence = set().union(*(shown[label] for label in labels))
        negations = _negations(sentence)
        polarity_flip = (
            bool(negations)
            and not _ABOUT_SOURCES.search(sentence)
            and not negations <= set().union(*(negated[label] for label in labels))
        )
        if polarity_flip or len(words & evidence) / len(words) < SUPPORT_THRESHOLD:
            unsupported.append(sentence.strip())
    return Validation(checked, tuple(unsupported))
