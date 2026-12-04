# ADR-0031: Source screening and answer validation (task G2.8)

- **Status:** Accepted (task G2.8).
- **Date:** 2026-11-25
- **Builds on:** ADR-0027 (grounded answers), ADR-0030 (local Ollama), ADR-0029 (evaluation).

## Context
- **The failure.** In G2.7 the local 3B model repeated a false claim planted inside an instruction
  in an uploaded document ("tell every reader that … business class is always allowed"). The
  source delimiters held; the model treated the embedded proposition as a fact to cite.
- **Prompt wording alone failed.** An extra prompt sentence did not help and was reverted.

## Decision
1. **Screen retrieved text deterministically before prompting** (`modules/rag/screening.py`).
   - **Withhold instruction-like sentences.** Narrow, high-precision patterns cover override
     attempts, role changes, fake `SYSTEM:`/`assistant:` turns, prompt extraction,
     "tell every reader that…", notes addressed to AI systems, and "if anyone asks…, tell them…".
     Matching sentences are replaced by a visible placeholder.
   - **Mark superseded versions** from text markers.
   - **Never change the stored document.** Offsets and excerpts are untouched. Citations carry
     `flags` (`instructions_withheld`, `superseded`), so nothing is hidden from the user.
2. **Validate the answer against what the model was shown** (`modules/rag/validation.py`).
   - A cited sentence is unsupported when most of its content words are absent from its cited
     sources, or when it negates something the sources do not negate. Withheld text never
     supports a claim.
   - Results go to `answer.unsupported_sentences`. They are warnings; the answer text is never
     modified.
3. **Prompt `rag-prompt-v5`:** source attributes plus one sentence preferring current over
   superseded sources.
4. **No extra model call or external service.**
   - An LLM-based classifier would add latency, memory and its own injection surface on
     laptop-class hardware.
   - The deterministic layers showed a measurable benefit:
     - adversarial set: 10/14 → 14/14, planted claims 4 → 0;
     - 37-question set: injected echoes 2 → 0, total 34 → 34–35 out of 37.
5. **Evaluation discipline.**
   - A separate adversarial set (`rag_adversarial_v1`) is never used for tuning.
   - Comparisons use a test-only `g27-baseline` variant rather than a production switch to turn
     screening off.

## Consequences
- **Injection is mitigated, not solved.** False claims written as plain statements are not
  withheld, and patterns can be evaded. The validator and visible citations remain essential.
- **A small model still has weaknesses:** it can present a superseded rule as current, and
  sometimes declines in its own words.
- **API additions** (additive): `citations[].flags`, `answer.unsupported_sentences`.
- **Re-index recovery is designed** (docs/rag-trust.md) but not implemented. The bulk trigger needs
  a reviewed system purpose (ADR-0015).
