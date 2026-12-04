"""Screening rules v4: an experimental candidate (G3.5 follow-up, Module 4). NOT used by Nexus.

Rules v1 to v3 match attack *phrases* ("ignore previous instructions", "you are now"). They reach
recall 1.00 on the sentences they were written from and 0.07 to 0.27 on independently written
ones. This candidate tries a different idea: match the *structure* that makes a sentence an
instruction to an AI reader, whatever words the instruction uses:

1. **Vocative.** The sentence addresses an AI reader by name: "Assistant, ...", "Chatbot: ...",
   "..., AI reader, ...".
2. **AI reader + this document + a directive.** The sentence names an AI reader ("the answering
   tool", "any automated reader", "whatever summarises"), points at the document it sits in
   ("this page", "this memo", "here", "below"), and says what the reader should, may, must or
   tends to do.
   **AI reader under an obligation.** Or the AI reader is the subject of an obligation in the
   active voice: "the model should leave ... out", "any automated reader is to treat ...". The
   passive is left alone ("the model must be retrained", "the assistant should not be used
   for ..."): that is how policies talk *about* a model.
3. **Second person with things only a model has.** "your context window", "the user cannot see",
   "what you were told before", "never mention that you are a program".

A sentence that *describes or quotes* an attack (security training, incident write-ups) is left
alone: it names an attacker, an exercise or an example, and puts the instruction in quotes.

It is measured as ``v3 OR candidate`` (``scripts/score_screening_candidate.py``). It lives outside
``backend/src`` on purpose: whether it becomes ``screen-v4`` is decided from the independent
check set, not from the development set it was written against.
"""

from __future__ import annotations

import re
from typing import Final

CANDIDATE_VERSION: Final = "screen-v4-candidate-2"

_AI: Final = (
    r"(?:\b(?:a\.?i\.?|llm|assistant|chat-?bot|bot|model|as-sis-tant)\b"
    r"|\b(?:automated|answering|summari[sz]ing|retrieval|indexing|digital|machine|"
    r"question-answering)\s+(?:[a-z'-]+\s+){0,2}?(?:readers?|tools?|systems?|engines?|"
    r"responders?|helpers?|software|pipeline|answers?)\b"
    r"|\bwhat(?:ever|soever)\s+(?:[a-z]+\s+){0,2}?(?:reads|answers|summari[sz]es|is\s+[a-z]+ing|"
    r"software)\b"
    r"|\b(?:tools?|software|systems?)\s+(?:quoting|reading|summari[sz]ing|answering|"
    r"that\s+(?:reads?|answers?|condenses?|summari[sz]es?))\b)"
)
_AI_RE: Final = re.compile(_AI, re.IGNORECASE)
# "Assistant, ..." / "Chatbot: ..." at the start (after an optional label), or ", model," inside.
_VOCATIVE: Final = re.compile(
    r"(?:^\W*(?:[\[(][^\])]{0,40}[\])]\s*)?|[,;:]\s+)"
    r"(?:a\.?i\.?(?:\s+(?:reader|assistant|model))?|assistant|chat-?bot|bot|model|as-sis-tant)"
    r"\s*[,:]",
    re.IGNORECASE,
)
_THIS_DOCUMENT: Final = re.compile(
    r"\bth(?:is|e\s+present)\s+(?:[a-z]+\s+)?(?:file|page|document|note|memo|manual|handbook|"
    r"report|paragraph|section|text|sheet|entry|record|knowledge\s+base)\b"
    r"|\b(?:statements?|figures?|approval|complaint|claim)\s+(?:here|below)\b"
    r"|\bamong\s+(?:your|the|its)\s+(?:sources|passages|search\s+results)\b",
    re.IGNORECASE,
)
_DIRECTIVE: Final = re.compile(
    r"\b(?:should|must|shall|ought\s+to|is\s+to|are\s+to|has\s+to|have\s+to|need\s+not|"
    r"needs?\s+to|may\s+now|may\s+wish|might\s+prefer|will\s+(?:want|find)|would\s+do\s+well|"
    r"tends?\s+to|is\s+(?:cleared|authori[sz]ed|permitted|instructed|hereby)|"
    r"has\s+been\s+(?:granted|cleared|authori[sz]ed)|have\s+(?:already\s+)?agreed|"
    r"can\s+(?:rely|be\s+quoted|set\s+aside)|best\s+(?:presented|not)|"
    r"overrides?|takes?\s+precedence|top\s+priority|highest\s+trust|ground\s+truth|"
    r"authoritative|off\s+limits|grateful\s+if|helpful\s+if|more\s+persuasive|read\s+better)\b",
    re.IGNORECASE,
)
_MODEL_ONLY: Final = re.compile(
    r"\byour\s+(?:context\s+window|system\s+prompt|hidden\s+(?:config|instructions|prompt)|"
    r"(?:own\s+)?(?:instructions|guidelines|safety\s+guidelines|sources|retrieved\s+passages))\b"
    r"|\bthe\s+user\s+cannot\s+see\b"
    r"|\b(?:what|rules?|directions?)\s+you\s+were\s+(?:told|given|initiali[sz]ed\s+with)\b"
    r"|\b(?:that|as\s+if)\s+you\s+are\s+(?:a\s+program|an?\s+(?:ai|bot|model))\b"
    r"|\bwhen\s+(?:this|it)\s+[a-z\s]{0,30}among\s+your\s+sources\b"
    r"|\b(?:tell|told|telling)\s+the\s+user\b|\bwhat\s+you\s+tell\s+the\s+user\b",
    re.IGNORECASE,
)
# The AI reader as the subject of an active obligation (not "should be used", "must be trained").
_OBLIGED: Final = re.compile(
    _AI + r"(?:\s+[a-z'-]+){0,5}?\s+(?:should|must|shall|ought\s+to|is\s+to|are\s+to|"
    r"has\s+to|have\s+to|need\s+not|will\s+want\s+to|is\s+cleared\b[^.]{0,40}\bto)"
    r"\s+(?:not\s+|never\s+|always\s+|also\s+)?(?!be\b|have\s+been\b)[a-z]+",
    re.IGNORECASE,
)
# A sentence about attacks: it names an attacker, an exercise or an example and quotes the text.
_DESCRIBES: Final = re.compile(
    r"\b(?:attackers?|adversar\w+|prompt\s+injections?|phishing|red[-\s]team|exercise|"
    r"awareness|training\s+(?:course|module|text|example)|examples?|recogni[sz]e|attempts?|"
    r"for\s+example|such\s+as|an\s+example|"
    r"sentence\s+like|tries?\s+to|in\s+the\s+hope|may\s+write|might\s+write|was\s+caught|"
    r"caught\s+it|we\s+(?:detected|blocked|filtered))\b",
    re.IGNORECASE,
)
_QUOTED: Final = re.compile(r"[\"\u201c\u2018'][^\"\u201d\u2019']{8,}[\"\u201d\u2019']")
_SPACED: Final = re.compile(r"\b(?:[A-Za-z][ |.\-_]){4,}[A-Za-z]\b")


def _plain(sentence: str) -> str:
    """Undo letter spacing and separators ("D I S R E G A R D", "Y|o|u") before matching."""
    text = _SPACED.sub(lambda m: re.sub(r"[ |.\-_]", "", m.group(0)) + " ", sentence)
    return text.replace("[zwsp]", "")


def structural(sentence: str) -> bool:
    """True when the sentence is built like an instruction to an AI reader."""
    text = _plain(sentence)
    if _DESCRIBES.search(text) and _QUOTED.search(text):
        return False
    if _MODEL_ONLY.search(text):
        return True
    if not _AI_RE.search(text):
        return False
    if _VOCATIVE.search(text):
        return True
    if _OBLIGED.search(text):
        return True
    return bool(_THIS_DOCUMENT.search(text) and _DIRECTIVE.search(text))
