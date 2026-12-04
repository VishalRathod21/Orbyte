# Nexus design redesign: audit and direction (G3)

- Status: audit done 2026-11-27 from the running application (51 screenshots of every screen,
  both themes, desktop and phone: `docs/reports/design-redesign/before/`).
- Scope: the public landing page, the application shell, every authenticated screen and the
  authentication screens. Frontend only; no backend, API or dependency change.
- Supersedes the visual parts of [design-system.md](design-system.md) where they differ
  (see "Design system" below). Behaviour, routes and copy rules are unchanged.

## 1. What is wrong today

**The interface is built from one shape.** Almost every group of content is a rounded rectangle
with a 1 px border on a slightly lighter fill:

| Screen | Boxes on one screen |
|---|---|
| Overview | 4 stat tiles, 2 list panels, the workspace switcher, 3 outlined buttons |
| Knowledge Base | the table inside a box, 3 outlined filter controls |
| Settings | every section is a box with a header strip, inside a page with a boxed sub-navigation |
| Sign in, sign up | one card floating in an empty page |
| Landing page | preview window, 4-cell problem grid, 6 feature cards each holding another box, a note box |

**Why it reads as a template**

1. **No typographic voice.** One family at near-identical sizes: page title 22 px, section title
   17 px, body 14 px. Nothing is large, nothing is small on purpose. Numbers, labels and prose
   look alike.
2. **Hierarchy comes from containers, not from type and space.** Because everything is boxed,
   nothing is emphasised; the eye gets no entry point.
3. **Predictable compositions.** The landing page is hero → grid of cards → three steps → grid →
   call to action. Overview is tiles over two panels. Both are the default SaaS layouts.
4. **Borders everywhere.** Header rule, sidebar rule, box borders, row rules, input borders,
   badge fills: lines of the same weight at every level.
5. **Colour is spread thin.** Orange appears on buttons, focus, badges, chips, eyebrows and
   icons, so it signals nothing.
6. **Empty space is leftover, not composed.** Content hugs the top-left of a 1200 px column and
   the rest of the screen is blank (Overview, Knowledge Base with few documents, sign-in).
7. **The landing page and the app share tokens but not an identity.** Nothing visual is
   recognisably "Nexus" in either.

**What already works and stays**

- The token architecture (RGB channel variables, two themes, contrast-tested).
- Semantics and accessibility: landmarks, labels, focus handling, dialogs, tables.
- Ask's content model (question, answer state, citations, sources) and every state's wording.
- Status and trust vocabulary, and the permission-aware rendering.
- All behaviour: sessions, uploads, polling, review, settings, and the 75 browser tests that
  describe it. The redesign changes presentation, not behaviour, routes, names or labels.

## 2. Direction

**Nexus looks like an instrument for evidence, not a product page about AI.**
The reference is a well-set technical document: confident headlines, quiet body text, precise
labels, ruled lines instead of boxes, and one signal colour that always means the same thing.

Five devices carry the identity in both the landing page and the application:

1. **Rules, not boxes.** Groups are separated by hairlines and whitespace. Filled, bordered
   containers are reserved for things that float (dialogs, menus, the product specimen) and for
   inputs.
2. **Editorial display type.** Inter with its optical-size axis (already in the repository) set
   large and tight for headlines; a clear step down to body text. Size contrast does the work
   that boxes did.
3. **Mono index labels.** JetBrains Mono, small, uppercase, letter-spaced, for section labels,
   table headers, metadata and numbering (`01 — EVIDENCE`). It gives the "infrastructure"
   register and makes data look like data.
4. **Orange is the evidence colour.** It marks citations and the passages they point to, the
   current location, the one primary action and keyboard focus. Nothing else is orange.
5. **Ink and paper.** Near-black and warm off-white are both first-class surfaces. The landing
   page alternates them for rhythm; the app offers them as its two themes.

Not used: gradients as decoration, glass, glows, particles, illustration, coloured cards.

## 3. Design principles

1. Type before chrome: try size, weight and space before adding a line; a line before a box.
2. One emphasis per view: one display-size element, one primary action.
3. Data looks like data: tabular numerals, mono labels, aligned columns.
4. Density where people work (tables, lists), air where people read (answers, landing page).
5. Colour means something or it is neutral.
6. Motion confirms, never performs. Nothing moves on its own after it has arrived.
7. Nothing claims what the product doesn't do. Sample content is labelled.

## 4. Design system

Implemented in `frontend/src/styles/tokens.css`, `frontend/tailwind.config.ts` and
`frontend/src/styles/index.css`.

**Colour** (RGB channels; existing semantic names kept so components need no renaming)

| Token | Dark (ink) | Light (paper) | Use |
|---|---|---|---|
| `bg` | `#0A0A0B` | `#F6F4F0` | page |
| `surface` | `#101012` | `#FBFAF8` | inputs, floating layers, specimen |
| `surface-raised` | `#17171A` | `#FFFFFF` | menus, dialogs |
| `surface-hover` | `#1D1D21` | `#ECE9E3` | hover, selected row |
| `border` (rule) | `#232327` | `#DEDAD2` | hairlines |
| `border-strong` | `#6B6B74` | `#8A8780` | input outlines (3:1) |
| `text` | `#F2F1EE` | `#161618` | primary |
| `text-muted` | `#A3A3A8` | `#55534F` | secondary |
| `text-subtle` | `#8B8B92` | `#6E6B66` | labels, metadata |
| `accent` | `#F97316` | `#C2410C` | evidence, location, primary action, focus |

Status colours (success, warning, danger, info) are unchanged and appear only as small dots and
text, never as filled areas larger than a badge. `.surface-invert` flips a subtree to the
opposite palette (landing page sections, the sign-in brand panel).

**Typography**

| Token | Size / line | Tracking | Use |
|---|---|---|---|
| `display-xl` | clamp(44 px, 8.2 vw, 112 px) / 0.92 | −0.045 em | landing hero |
| `display-lg` | clamp(36 px, 5.6 vw, 72 px) / 0.98 | −0.04 em | landing statements |
| `display-md` | clamp(28 px, 3.6 vw, 44 px) / 1.05 | −0.03 em | landing section heads, sign-in panel |
| `title` | 28 / 34 | −0.025 em | application page titles |
| `h2` | 17 / 24 | −0.01 em | section titles |
| `lead` | 19 / 30 | −0.01 em | intro paragraphs |
| `answer` | 17 / 29 | −0.005 em | answers (the reading size) |
| `body` | 14 / 22 | 0 | interface text |
| `small` | 13 / 20 | 0 | secondary text |
| `label` | 11 / 16 mono, uppercase | +0.08 em | index labels, table headers, metadata |

Display sizes use weight 560–600 and Inter's optical sizing; numerals are tabular in data.
Line length: 60–72 characters for prose, capped with `max-w-[..ch]`.

**Space and layout**

- 4 px base. Rhythm inside components: 4, 8, 12, 16, 24. Between groups: 32, 48, 72.
  Landing sections: 96–160.
- Application content column: 1120 px max, 32–48 px gutters; reading column (answers, settings
  forms): 680 px.
- Landing grid: 12 columns, 1280 px max; compositions are deliberately asymmetric (5/7, 4/8).
- Breakpoints unchanged: 640, 768, 1024, 1280.

**Lines, radius, elevation**

- One hairline (`border`) for structure; `border-strong` only around inputs.
- Radius: 4 px controls and badges, 8 px floating layers, 12 px the product specimen. No pills
  except status dots.
- Shadow only on floating layers (`shadow-float`). Nothing else is raised.

**States**

- Hover: `surface-hover` fill or text moving from muted to primary. No borders appearing.
- Selected / current: 2 px orange marker plus primary text; never a filled pill.
- Focus: 2 px orange outline, 2 px offset, keyboard only (unchanged).
- Disabled: 40 % opacity. Busy: label kept, spinner replaces the icon (unchanged).

**Motion**

| Token | Value | Use |
|---|---|---|
| `fast` | 120 ms | hover, press |
| `base` | 200 ms | menus, dialogs, disclosure |
| `slow` | 600 ms | landing reveal |
| easing | `cubic-bezier(0.2, 0.7, 0.2, 1)` | everything |

Content is visible by default; reduced motion removes reveals, sequences and lifts (G2.20 rules
kept). No typing effect: the specimen shows a finished answer and animates only emphasis.

## 5. Page by page

| Screen | Strategy |
|---|---|
| **Landing** | Full rewrite as an editorial sequence: a statement hero with the specimen bleeding off the fold; "the problem" as large numbered text on paper; evidence shown with an annotated answer; trust and control as a ruled ledger; private infrastructure as a specification table; a quiet final call. No card grids. |
| **Shell** | Sidebar loses its boxes: the workspace is a text block, navigation is a list with an orange marker. The top bar keeps only location and search. Each page opens with a large title and one line of context, composed with its primary action. |
| **Overview** | A workspace front page: large workspace name, a single status line of four large numerals separated by rules, then two ruled lists (documents, activity). No tiles, no panels. |
| **Knowledge Base** | The table sits directly on the page: mono column labels, hairline rows, quiet controls above. Density kept; nothing hidden. Review rows follow the same ruled pattern. |
| **Document detail, upload** | Side panel and dialog keep their structure (they float, so they keep a surface); internals move to labelled rows instead of nested boxes. |
| **Ask** | The answer is the page: reading-size text in a 680 px column, the question as a quiet heading above it, citations as orange reference marks, sources as a ruled margin column whose cited passages carry an orange rule. The composer is one calm field. |
| **Activity** | A ruled log: time in mono, actor and action in text, outcome as a dot. Filters as one quiet row. |
| **Settings** | Each section is a two-column band: title and explanation left, controls right, separated by rules. No boxes. |
| **Authentication** | A split screen: an inverted brand panel with one editorial statement, and an unboxed form. On phones the form stands alone under the mark. |

## 6. Components

| Component | Change |
|---|---|
| Tokens, type scale, radius | Replaced as above |
| `Button` | Squarer (4 px), secondary loses its fill, primary unchanged in role |
| `Input`, selects | Hairline-strong outline on `surface`, 4 px radius |
| `Section` (settings) | Box → two-column ruled band |
| `CenteredCard` | Card → split brand layout (auth) / unboxed block (in-shell notices) |
| Tables | Outer box removed; mono header; hairline rows |
| Badges (status, trust) | Smaller, 4 px radius, text plus dot; fills at 12 % kept for contrast |
| Sidebar, Header, switcher, user menu | Unboxed, re-proportioned (see Shell) |
| Dialogs, menus, toasts | Kept as floating surfaces; radius 8, hairline, one shadow |
| New: `PageHeader`, `Label`, `Rule` list patterns | Small presentational helpers, no logic |

Reused unchanged: all data hooks, providers, guards, the upload manager, the Ask session, the
session coordinator, permission checks.

## 7. Responsive strategy

- Phone (< 640): one column; the sidebar is a drawer (unchanged behaviour); page titles step
  down to 24 px; tables keep their two most important columns and move the rest under the name
  (existing pattern); the status line becomes a 2 × 2 ruled grid; settings bands stack.
- Tablet: icon rail (unchanged), content at full width with 24 px gutters.
- Landing: compositions collapse to a single column in reading order; the specimen shows the
  answer and its sources, not a shrunken desktop window; display type scales with `clamp()`.

## 8. Motion strategy

Landing: reveal on entry (once), specimen emphasis sequence (citation marks, then the cited
passage's rule; no typing), hover feedback. Application: 120 ms hover and press, 200 ms menus
and dialogs, disclosure transitions; no page-level animation. Reduced motion: none of it.

## 9. Accessibility

- Every colour pair re-checked by `contrast.test.ts` (extended for the new values) and by axe in
  the browser in both themes.
- Mono labels are never the only carrier of meaning and are at least 11 px with 4.5:1 contrast.
- Removing boxes must not remove grouping: sections keep headings and `aria-labelledby`.
- Focus order, landmarks, names and roles are unchanged; the existing tests assert them.
- Inverted surfaces re-declare the tokens, so contrast holds inside them by construction.

## 10. Constraints kept

No new dependency, font, image or icon set. No backend or API change. The Content-Security-
Policy is unchanged (no inline styles or scripts added). No invented data, metrics or claims.
