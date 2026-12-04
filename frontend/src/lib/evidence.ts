/**
 * What became of a cited source (Milestone 4). Stored citations (agent runs, saved conversations)
 * keep the metadata they had when the answer was given; the API adds `availability`, read when
 * the record is shown:
 *
 * - `available`: the document is still in the workspace and usable as evidence.
 * - `deleted`: it was deleted after the answer. The citation is a record of what was cited, not
 *   evidence that can be opened.
 * - `quarantined`: a review excluded it from answers.
 * - `unavailable`: it can't be found in this workspace.
 * - `purged` (Milestone 4.1): deleted and then permanently purged after the grace period. Its
 *   text, file and index are gone; the record shows a placeholder instead of the file name.
 *
 * Anything else is shown by its code, never as available.
 */
export interface SourceState {
  available: boolean;
  label: string;
  note: string | null;
}

const AVAILABLE: SourceState = { available: true, label: "Available", note: null };

const STATES: Record<string, SourceState> = {
  available: AVAILABLE,
  deleted: {
    available: false,
    label: "Source deleted",
    note: "This document was deleted after the answer was given. The citation is kept as a record.",
  },
  quarantined: {
    available: false,
    label: "Source quarantined",
    note: "A review excluded this document from answers after it was cited.",
  },
  unavailable: {
    available: false,
    label: "Source unavailable",
    note: "This document can't be found in this workspace.",
  },
  purged: {
    available: false,
    label: "Source permanently deleted",
    note: "This document was deleted and its content permanently removed. The citation is kept as a record.",
  },
};

export function sourceState(availability: string | null | undefined): SourceState {
  if (availability === null || availability === undefined) return AVAILABLE;
  return STATES[availability] ?? { available: false, label: availability, note: null };
}
