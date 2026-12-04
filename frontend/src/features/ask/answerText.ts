/**
 * Turns the model's plain-text answer into a small, safe structure: paragraphs and lists, with
 * `[S1]` labels as citation tokens. It is rendered as React text nodes, never as HTML, because
 * model output (and the document text it quotes) is untrusted.
 *
 * - A label becomes a citation only if the response has a citation with that label. Unknown
 *   labels stay as plain text: the UI never invents a source.
 * - Sentences the backend lists in `unsupported_sentences` are marked, so they can be underlined.
 */

export type Inline =
  | { type: "text"; text: string; unsupported: boolean }
  | { type: "citation"; label: string; unsupported: boolean };

export type Block =
  | { type: "paragraph"; inlines: Inline[] }
  | { type: "list"; ordered: boolean; items: Inline[][] };

const LABEL = /\[S(\d{1,3})\]/g; // the backend's citation format (rag/prompt.py)
const BULLET = /^\s*[-*•]\s+(.*)$/;
const NUMBERED = /^\s*\d{1,3}[.)]\s+(.*)$/;

function tokenize(text: string, known: ReadonlySet<string>, unsupported: boolean): Inline[] {
  const out: Inline[] = [];
  let last = 0;
  for (const match of text.matchAll(LABEL)) {
    const label = `S${Number(match[1])}`;
    if (!known.has(label)) continue; // not a returned source: leave the characters as text
    const index = match.index ?? 0;
    if (index > last) out.push({ type: "text", text: text.slice(last, index), unsupported });
    out.push({ type: "citation", label, unsupported });
    last = index + match[0].length;
  }
  if (last < text.length) out.push({ type: "text", text: text.slice(last), unsupported });
  return out;
}

function inlines(text: string, known: ReadonlySet<string>, flagged: readonly string[]): Inline[] {
  // Mark the ranges of this text that are sentences the backend could not support.
  const ranges: Array<[number, number]> = [];
  for (const sentence of flagged) {
    const needle = sentence.trim();
    if (!needle) continue;
    let from = 0;
    for (;;) {
      const at = text.indexOf(needle, from);
      if (at < 0) break;
      ranges.push([at, at + needle.length]);
      from = at + needle.length;
    }
  }
  ranges.sort((a, b) => a[0] - b[0]);
  const out: Inline[] = [];
  let cursor = 0;
  for (const [start, end] of ranges) {
    if (start < cursor) continue; // overlapping match
    if (start > cursor) out.push(...tokenize(text.slice(cursor, start), known, false));
    out.push(...tokenize(text.slice(start, end), known, true));
    cursor = end;
  }
  if (cursor < text.length) out.push(...tokenize(text.slice(cursor), known, false));
  return out;
}

export function parseAnswer(
  text: string,
  knownLabels: Iterable<string>,
  unsupportedSentences: readonly string[] = [],
): Block[] {
  const known = new Set(knownLabels);
  const blocks: Block[] = [];
  let paragraph: string[] = [];
  let list: { ordered: boolean; items: string[] } | null = null;

  const flushParagraph = () => {
    if (paragraph.length) {
      blocks.push({
        type: "paragraph",
        inlines: inlines(paragraph.join(" "), known, unsupportedSentences),
      });
      paragraph = [];
    }
  };
  const flushList = () => {
    if (list) {
      blocks.push({
        type: "list",
        ordered: list.ordered,
        items: list.items.map((item) => inlines(item, known, unsupportedSentences)),
      });
      list = null;
    }
  };

  for (const raw of text.replace(/\r\n?/g, "\n").split("\n")) {
    const line = raw.trimEnd();
    const bullet = BULLET.exec(line);
    const numbered = bullet ? null : NUMBERED.exec(line);
    if (bullet || numbered) {
      flushParagraph();
      const ordered = Boolean(numbered);
      if (list && list.ordered !== ordered) flushList();
      list ??= { ordered, items: [] };
      list.items.push((bullet ?? numbered)?.[1] ?? "");
    } else if (!line.trim()) {
      flushParagraph();
      flushList();
    } else if (list && /^\s{2,}\S/.test(raw) && list.items.length > 0) {
      list.items[list.items.length - 1] += ` ${line.trim()}`; // continuation of a list item
    } else {
      flushList();
      paragraph.push(line.trim());
    }
  }
  flushParagraph();
  flushList();
  return blocks;
}

/** The answer as plain text for the clipboard (labels kept, exactly as returned). */
export function plainAnswer(text: string): string {
  return text.trim();
}
