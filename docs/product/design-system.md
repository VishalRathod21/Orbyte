# Design system (G2.14)

> **Superseded in part by G3.** Colours, type scale, radius, borders and layout rules are now
> defined in [design-redesign-audit.md](design-redesign-audit.md), section 4. Behaviour and
> wording rules in this document still apply.

**Direction:** premium, minimal, professional. Near-black surfaces, white text, muted grey
secondary text, and one restrained orange accent for the important action. No gradients, no
glassmorphism, no colourful dashboard cards. Colour carries **meaning** (status, trust, danger),
never decoration.

The implementation is Tailwind CSS theme tokens with shadcn/ui (Radix) components re-skinned to
these tokens ([frontend-architecture.md](frontend-architecture.md)).

## Theme decision

- **Dark is the default.** Light is supported through the same tokens. The user chooses Dark,
  Light or System in the user menu; the choice is stored in `localStorage` as preference only.
- **Every token pair below meets WCAG 2.2 AA:** 4.5:1 for text, 3:1 for UI boundaries and
  icons. The ratios were computed with the WCAG relative-luminance formula, against the surface
  each token is used on (light: white).
- **G2.15:** `frontend/src/styles/contrast.test.ts` recomputes every pair from
  `frontend/src/styles/tokens.css`, now including text on hover rows, inside menus and on badge
  tints. That check found four failures in the G2.14 values (corrected below, each marked
  **G2.15**).

## Colour tokens

### Dark (default)

| Token | Value | Use | Contrast |
|---|---|---|---|
| `--bg` | `#0B0B0C` | App background | – |
| `--surface` | `#111113` | Cards, sidebar, table | – |
| `--surface-raised` | `#18181B` | Dialogs, popovers, menus | – |
| `--surface-hover` | `#1F1F23` | Row and item hover | – |
| `--border` | `#27272A` | Dividers, card borders | decorative |
| `--border-strong` | `#6B6B74` | Inputs, focusable outlines at rest | 3.57:1 on `--surface` |
| `--text` | `#EDEDEF` | Primary text | 16.8:1 on `--bg` |
| `--text-muted` | `#A1A1AA` | Secondary text, labels | 7.4:1 on `--surface` |
| `--text-subtle` | `#8B8B94` | Placeholders, timestamps | 5.6:1 on `--surface` |
| `--accent` | `#F97316` | Primary button background, focus ring, active nav marker | 7.0:1 on `--bg` |
| `--accent-hover` | `#FB8A3C` | Primary hover | – |
| `--accent-fg` | `#0B0B0C` | Text on `--accent` (**not white:** white on orange is 2.8:1 and fails) | 7.0:1 |
| `--focus` | `#F97316` | 2 px focus ring with 2 px offset | 7.0:1 |
| `--success` | `#22C55E` | Ready dot, Clean or Approved badge text | 8.3:1 |
| `--warning` | `#EAB308` | Flagged, Processing, unsupported-sentence notes | 9.8:1 |
| `--danger` | `#F87171` | Failed, Quarantined, destructive text | 6.8:1 |
| `--danger-fg` | `#0B0B0C` | Text on a solid `--danger` button (**G2.15:** white on `#F87171` is 2.8:1 and fails) | 7.1:1 |
| `--info` | `#60A5FA` | Informational notes | 7.4:1 |
| `--neutral-dot` | `#71717A` | Queued, Cancelled, Unscreened | 3.9:1 (icon) |

Status and badge backgrounds use the status colour at 12% alpha over `--surface`, with text in the
full status colour. Status is **never colour-only**: it always has a label or text.

### Light

| Token | Value |
|---|---|
| `--bg` | `#FAFAFA` |
| `--surface` | `#FFFFFF` |
| `--surface-raised` | `#FFFFFF` (with border) |
| `--surface-hover` | `#F4F4F5` |
| `--border` | `#E4E4E7` |
| `--border-strong` | `#8A8A93` (3.4:1) |
| `--text` | `#18181B` (17.7:1) |
| `--text-muted` | `#52525B` (7.7:1) |
| `--text-subtle` | `#6B6B74` (5.3:1; **G2.15:** `#71717A` is 4.4:1 on `--surface-hover`, where shortcut hints sit) |
| `--accent` | `#C2410C` (a darker orange, so white text passes) |
| `--accent-hover` | `#9A3412` (darker on hover; G2.15, previously unspecified) |
| `--accent-fg` | `#FFFFFF` (5.2:1; the brighter `#EA580C` would be 3.6:1 and fail) |
| `--success` | `#166534` (7.1:1; **G2.15:** `#15803D` is 4.3:1 on its own 12% badge tint) |
| `--warning` | `#854D0E` (6.9:1; **G2.15:** `#A16207` is 4.2:1 on its own 12% badge tint) |
| `--danger` | `#B91C1C` (6.5:1) |
| `--danger-fg` | `#FFFFFF` (6.5:1) |
| `--info` | `#1D4ED8` (6.7:1) |

## Typography

- **Families:**
  - **Inter** (UI, variable font, self-hosted; no third-party font CDN at runtime, so no
    request leaks).
  - **JetBrains Mono** for ids, hashes, offsets, codes, request ids and API keys.
- **Numbers:** `font-variant-numeric: tabular-nums` in tables and counters.

| Token | Size / line height | Weight | Use |
|---|---|---|---|
| `display` | 28 / 36 | 600 | Auth card titles only |
| `h1` | 22 / 30 | 600 | Page title |
| `h2` | 17 / 24 | 600 | Section and card titles |
| `body` | 14 / 22 | 400 | Default UI text |
| `body-strong` | 14 / 22 | 500 | Table primary column, labels |
| `answer` | 15 / 26 | 400 | Ask answers (longer reading) |
| `small` | 13 / 20 | 400 | Secondary text, help |
| `caption` | 12 / 16 | 500 | Badges, timestamps, column headers (uppercase off) |
| `mono` | 13 / 20 | 400 | Ids and codes |

## Spacing, radii, shadows

- **Spacing scale** (px): 0, 2, 4, 8, 12, 16, 20, 24, 32, 40, 48, 64. Default gaps are 8 inside
  components, 16 between related blocks and 24–32 between sections.
- **Radii:** 6 for inputs, buttons, badges and menus; 10 for cards, dialogs and panels; 9999 for
  dots and avatars.
- **Shadows:** only on floating layers (menus, dialogs, toasts): `0 8px 24px rgb(0 0 0 / 0.4)`
  in dark, and `0 8px 24px rgb(0 0 0 / 0.08)` in light. Cards have none; borders do the work.

## Layout dimensions

| Element | Size |
|---|---|
| Sidebar | 240 px expanded, 64 px rail; item height 36 px; icon 16 px |
| Header | 56 px |
| Content | Max 1200 px, padding 32 px (24 below 1024, 16 below 640) |
| Ask column | Max 760 px; Sources panel 400 px; history rail 200 px |
| Detail side panel | 480 px |
| Settings sub-navigation | 200 px |
| Dialogs | 440 (confirm), 560 (forms, upload), 640 (command menu) |
| Table row | 44 px (compact 36 px for the audit log) |
| Breakpoints | 640, 768, 1024, 1280 |

## Components

### Buttons (height 32; 36 in auth cards)

| Variant | Look | Use |
|---|---|---|
| Primary | `--accent` background, `--accent-fg` text, weight 500 | **One per view:** the main action |
| Secondary | `--surface-raised` background, `--border-strong` border, `--text` | Other actions |
| Ghost | Transparent, `--text-muted`, with `--surface-hover` on hover | Toolbars, row actions |
| Danger | Transparent with `--danger` text; solid `--danger` background with `--danger-fg` text inside the confirm dialog | Delete, Quarantine, Revoke |
| Icon | 32×32 ghost with `aria-label` and tooltip | Copy, close, menus |

- **States:** hover, active (darken 4%), focus-visible ring, disabled (40% opacity, `cursor:
  not-allowed`, with a tooltip saying why), and loading (spinner replaces the leading icon; the
  label stays, so the width is stable).

### Inputs
- 32 px high, `--surface` background, `--border-strong` border, radius 6. Focus shows an accent
  ring.
- Errors: `--danger` border and a message below, linked with `aria-describedby`.
- Labels always visible, above the field. Placeholders are never used as labels.
- The textarea (Ask composer) grows from 1 to 8 lines.

### Tables
- Header row: `caption` style in `--text-muted`, sticky. Row hover uses `--surface-hover`.
- The whole row is clickable when it has a detail view; the row menu is the last column.
- Numbers are right-aligned.
- Pagination is "Load more" (cursor APIs).
- Selection is not used in the MVP.

### Dialogs
- Centered, `--surface-raised`, radius 10, 24 px padding.
- Title (h2), body, and actions right-aligned: Cancel, then the primary or danger action.
- Focus trapped. Esc closes, except one-time-secret dialogs.
- Destructive confirms state the consequence and the object name.

### Dropdowns and menus
- Radix menus with 32 px items, keyboard navigation, type-ahead, and shortcut hints on the right.
- Non-modal (G2.15): a modal Radix menu hides the rest of the page with `aria-hidden` while it
  still contains focusable elements, which axe reports as serious (`aria-hidden-focus`). Focus
  still moves into the menu, and Escape returns it.
- Destructive items are last, after a separator, in `--danger`.

### Toasts
- Bottom-right, at most 3, auto-dismiss after 5 s (errors stay until dismissed).
- `role="status"` for success and `role="alert"` for errors.
- One optional action (for example "View").

### Status indicators
- **Ingestion status (dot and label):**

  | Status | Dot | Label |
  |---|---|---|
  | `pending` | neutral | "Queued" |
  | `processing` | warning, animated pulse (off with `prefers-reduced-motion`) | "Processing" |
  | `ready` | success | "Ready" |
  | `failed` | danger | "Failed" |
  | `cancelled` | neutral | "Cancelled" |

- **Trust (badge, sentence case):**

  | Level | Badge |
  |---|---|
  | `clean` | "Clean", success |
  | `flagged` | "Flagged", warning |
  | `approved` | "Approved", success with a check icon |
  | `quarantined` | "Quarantined", danger |
  | `unscreened` | "Unscreened", neutral |

- **Model tier (badge):** "Fast" neutral; "Quality" accent outline.
- **Local inference:** a small success dot with "Local inference" in the sidebar footer.

### Skeleton loaders
- `--surface-hover` blocks in the final layout shape, with a shimmer at most 1.5 s per cycle (off
  with reduced motion).
- No skeleton for durations under 300 ms, which avoids flashing.

### Empty states
- An icon (24 px, `--text-subtle`), a title (h2), one sentence, then one primary and at most one
  secondary action, centered in the region.
- Variants: first run, no results ("Clear filters"), permission ("You don't have access to this.
  Owners and admins can…"), and not-yet-available (BD features).

### Error states
- Inline region: a 3 px `--danger` left edge, title, one sentence, and "Try again".
- "Details" disclosure: error `code`, HTTP status, and request id (mono, copyable).
- Never show stack traces, provider text, prompts or document content.

## Interaction and accessibility rules

- **Keyboard-complete.**
  - Visible focus everywhere.
  - Skip link to the main content.
  - Dialogs trap focus.
  - Citation chips are buttons.
  - Tables use row links.
- **Shortcuts:**
  - `Cmd/Ctrl+K` command menu; `/` focuses Ask; `?` shortcuts help; `g` then a letter to
    navigate.
  - In the Review tab: J, K, A, Q.
  - Shortcuts are disabled while typing in inputs.
- **Live regions:**
  - Processing status changes are announced politely ("handbook.md is ready").
  - A finished answer is announced ("Answer ready, 2 sources cited").
- **Motion:** at most 150 ms ease-out for menus and panels; everything honours
  `prefers-reduced-motion`.
- **Touch targets:** at least 32 px desktop and 44 px on touch breakpoints.
- **Language:** sentence case; verb plus noun for buttons ("Upload documents"); no jargon in
  end-user copy. "Chunk" appears only in details; users see "passage" in Ask.
