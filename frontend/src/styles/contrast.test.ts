/// <reference types="node" />
/**
 * Recomputes WCAG 2.2 contrast for every token pair the design system relies on, straight from
 * tokens.css, so a token edit cannot silently reintroduce a G2.14 contrast failure.
 * Text needs 4.5:1; UI boundaries, focus rings and icons need 3:1.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

type RGB = [number, number, number];

const css = readFileSync(join(process.cwd(), "src/styles/tokens.css"), "utf-8");

function block(selector: string): Record<string, RGB> {
  const start = css.indexOf(selector);
  const body = css.slice(css.indexOf("{", start) + 1, css.indexOf("}", start));
  const out: Record<string, RGB> = {};
  for (const match of body.matchAll(/--([a-z-]+):\s*(\d+)\s+(\d+)\s+(\d+);/g)) {
    out[match[1]!] = [Number(match[2]), Number(match[3]), Number(match[4])];
  }
  return out;
}

function luminance([r, g, b]: RGB): number {
  const lin = (c: number) => {
    const s = c / 255;
    return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
}

export function ratio(a: RGB, b: RGB): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x) as [number, number];
  return (hi + 0.05) / (lo + 0.05);
}

/** Colour `fg` at `alpha` composited over `bg`. */
function over(fg: RGB, alpha: number, bg: RGB): RGB {
  return [0, 1, 2].map((i) => Math.round(fg[i]! * alpha + bg[i]! * (1 - alpha))) as RGB;
}

const WHITE: RGB = [255, 255, 255];
const themes = { dark: block(":root,"), light: block(':root[data-theme="light"]') };

describe.each(Object.entries(themes))("%s theme tokens", (_name, t) => {
  const pairs: Array<[string, string, string, number]> = [
    ["text", "bg", "primary text", 4.5],
    ["text", "surface", "primary text on cards", 4.5],
    ["text", "surface-raised", "text in dialogs", 4.5],
    ["text-muted", "surface", "secondary text", 4.5],
    ["text-muted", "surface-hover", "secondary text on hover rows", 4.5],
    ["text-subtle", "surface", "placeholders, timestamps", 4.5],
    ["text-subtle", "surface-hover", "shortcut hints on hover and active rows", 4.5],
    ["text-subtle", "surface-raised", "hints in menus and dialogs", 4.5],
    ["border-strong", "surface", "input borders", 3],
    ["accent-fg", "accent", "primary button label", 4.5],
    ["focus", "bg", "focus ring", 3],
    ["focus", "surface", "focus ring on cards", 3],
    ["success", "surface", "success text", 4.5],
    ["warning", "surface", "warning text", 4.5],
    ["danger", "surface", "danger text", 4.5],
    ["info", "surface", "info text", 4.5],
    ["neutral-dot", "surface", "neutral status dot", 3],
    ["danger-fg", "danger", "solid danger button label", 4.5],
    // G3: content sits directly on the page (rules instead of boxes), so the page is a text
    // background in its own right; orange is used as text for citations and labels.
    ["text-muted", "bg", "secondary text on the page", 4.5],
    ["text-subtle", "bg", "labels and metadata on the page", 4.5],
    ["accent", "bg", "citation marks and accent labels on the page", 4.5],
    ["accent", "surface", "citation marks on inputs and floating layers", 4.5],
    ["success", "bg", "success text on the page", 4.5],
    ["warning", "bg", "warning text on the page", 4.5],
    ["danger", "bg", "danger text on the page", 4.5],
    ["info", "bg", "info text on the page", 4.5],
    ["border-strong", "bg", "input outlines on the page", 3],
  ];

  it.each(pairs)("%s on %s (%s) meets %s:1", (fg, bg, _use, min) => {
    expect(t[fg], fg).toBeDefined();
    expect(t[bg], bg).toBeDefined();
    expect(ratio(t[fg]!, t[bg]!)).toBeGreaterThanOrEqual(min);
  });

  it.each(["success", "warning", "danger", "info"])(
    "%s badge text on its 12 percent tint meets 4.5:1",
    (tone) => {
      const tint = over(t[tone]!, 0.12, t.surface!);
      expect(ratio(t[tone]!, tint)).toBeGreaterThanOrEqual(4.5);
    },
  );

  it("muted badge text on the neutral 12% tint meets 4.5:1", () => {
    expect(
      ratio(t["text-muted"]!, over(t["neutral-dot"]!, 0.12, t.surface!)),
    ).toBeGreaterThanOrEqual(4.5);
  });
});

describe("documented failures stay fixed", () => {
  it("white on the dark-theme orange fails, which is why --accent-fg is near-black", () => {
    expect(ratio(WHITE, themes.dark.accent!)).toBeLessThan(4.5);
  });

  it("the G2.14 light success and warning fail on their badge tint (corrected in G2.15)", () => {
    const tint = (c: RGB) => over(c, 0.12, WHITE);
    expect(ratio([0x15, 0x80, 0x3d], tint([0x15, 0x80, 0x3d]))).toBeLessThan(4.5);
    expect(ratio([0xa1, 0x62, 0x07], tint([0xa1, 0x62, 0x07]))).toBeLessThan(4.5);
  });

  it("white on the dark-theme danger fails, which is why --danger-fg is near-black (G2.15)", () => {
    expect(ratio(WHITE, themes.dark.danger!)).toBeLessThan(4.5);
  });

  it("the brighter light-theme orange #EA580C would fail with white text", () => {
    expect(ratio(WHITE, [0xea, 0x58, 0x0c])).toBeLessThan(4.5);
  });
});
