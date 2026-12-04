# Wireframes (G2.14)

**How to read these:**
- Low fidelity, drawn at 1440 × 900 unless noted.
- Behaviour, copy and states are in [screen-specifications.md](screen-specifications.md); tokens
  and dimensions are in [design-system.md](design-system.md).
- Legend:
  - `[Button]` secondary, `[■ Button]` primary (orange);
  - `( )` toggle, `▾` dropdown, `⋯` row menu;
  - `●` status dot, `‹Badge›` badge, `░░░` skeleton.

## 0. App shell (all `/w/:slug/*` pages)

```text
┌──────────────────────┬──────────────────────────────────────────────────────────────────────┐
│ [N] Nexus            │ Breadcrumb / Page title                          [secondary] [■ Primary]│ 56px header
│┌────────────────────┐├──────────────────────────────────────────────────────────────────────┤
││● Acme Ops        ▾ ││                                                                      │
││  acme-ops          ││                         PAGE CONTENT                                 │
│└────────────────────┘│                 (max width 1200, padding 32)                         │
│ ◻ Overview       g o │                                                                      │
│ ◻ Ask            g a │                                                                      │
│ ◻ Knowledge Base  (3)│                                                                      │
│ ◻ Activity       g y │                                                                      │
│──────────────────────│                                                                      │
│ ◻ Settings       g s │                                                                      │
│                      │                                                                      │
│ ● Local inference    │                                                                      │
│ (PS) Priya S.      ▾ │                                                                      │
└──────────────────────┴──────────────────────────────────────────────────────────────────────┘
  240px sidebar (64px rail when collapsed)
```

- **Degraded banner:** shown above the header when `/readyz` reports a failure: "Some Nexus
  services are unavailable. Answers or processing may fail." It can be dismissed per session.
- **Toasts:** bottom-right stack, at most 3.
- **Command menu:** a centered dialog, 640 px wide.

## 1. Login (`/login`), centered card, no shell

```text
                         ┌──────────────────────────────────┐
                         │ [N] Nexus                        │
                         │ Sign in to your workspace        │
                         │                                  │
                         │ Email                            │
                         │ [______________________________] │
                         │ Password                 [show]  │
                         │ [______________________________] │
                         │ ▸ Signing in to a specific workspace?
                         │                                  │
                         │ [■        Sign in              ] │
                         │ Forgot password?   Create account│
                         └──────────────────────────────────┘
                          400px card · error text above button
```

- **Signup** (`/signup`): same card, 440 px. Fields: name, email, password with policy hints,
  organization name, workspace URL (prefix `…/w/` plus the editable slug), then [■ Create
  workspace].
- **Invite** (`/invite`): same card, "Join <workspace>". The workspace name isn't known before
  accepting, so the heading is "Accept your invitation". Fields: name and password, then
  [■ Join workspace].
- **Session expired:** card with "Your session ended", the reason, and [■ Sign in again].

## 2. Overview (`/w/:slug`)

```text
Overview                                                  [Upload documents] [■ Ask a question]
┌─────────────┐ ┌─────────────┐ ┌─────────────┐ ┌─────────────┐
│ 128         │ │ 3           │ │ 1           │ │ 2           │
│ Ready       │ │ Processing  │ │ Failed      │ │ Needs review│  ← links to filtered views
└─────────────┘ └─────────────┘ └─────────────┘ └─────────────┘
┌ Recent documents ─────────────────────── View all ┐ ┌ Recent activity ────────────────┐
│ ▤ travel-policy-2026.md  ● Ready   ‹Clean›   2m   │ │ Daniel approved notice.md   5m  │
│ ▤ office-notice.md       ● Ready   ‹Flagged› 1h   │ │ Priya uploaded travel…md    2m  │
│ ▤ handbook.md            ● Processing  —     now  │ │ … (audit:read only)             │
└───────────────────────────────────────────────────┘ └─────────────────────────────────┘
┌ Recent questions (this session) ──────────────────┐
│ "When is business class allowed?"   Answered · 4s │
└───────────────────────────────────────────────────┘
```

**Empty workspace:**

```text
Overview
┌ Get started ─────────────────────────────────────────────────────────┐
│ ① Upload your first document        [■ Upload documents]             │
│ ② Wait for processing               (ticks when a document is Ready) │
│ ③ Ask a question about it           [Ask a question] (enabled at ②)  │
└──────────────────────────────────────────────────────────────────────┘
```

- **Tiles:** 4 per row; 2 per row below 1024 px; 1 below 640 px.

## 3. Ask (`/w/:slug/ask`)

```text
Ask                                                                         [Sources ▸]
┌ This session ┐┌──────────── conversation (max 760) ─────────────┐┌ Sources (400) ───────────┐
│ + New        ││                                                  ││ Cited in answer          │
│ When is bus… ││  When is business class allowed?                 ││ ┌──────────────────────┐ │
│ What is the… ││                                                  ││ │[S1] travel-policy-…  │ │
│              ││  Business class is allowed for flights of six    ││ │chunk 0 · ▮▮▮▮▯ .88   │ │
│ (in memory;  ││  hours or longer with VP approval [S1].          ││ │"Business class is …" │ │
│  lost on     ││                                                  ││ │‹Clean›               │ │
│  reload)     ││  ⚠ 1 sentence isn't clearly supported  ▸         ││ └──────────────────────┘ │
│              ││  Fast · llama3.2:3b · 4.1 s  [Copy] [Ask with    ││ ▸ Also retrieved (3)     │
│              ││                                     Quality]     ││                          │
│ 200px,       ││                                                  ││ Used 4 of 7 candidates   │
│ collapsible  ││──────────────────────────────────────────────────││ · bge-small              │
│              ││ ┌──────────────────────────────────────────────┐ ││                          │
│              ││ │ Ask about your documents…                    │ ││                          │
│              ││ │                                              │ ││                          │
│              ││ └──────────────────────────────────────────────┘ ││                          │
│              ││ [Fast ▾] ( ) Sources only  ⚙      [■ Ask  ⏎]    ││                          │
└──────────────┘└──────────────────────────────────────────────────┘└──────────────────────────┘
```

- **Pending turn:**
  - Question text, then `░░░░░░░ Searching documents… 2 s` and `[Stop]`.
  - Then `░░░░ Writing answer… 6 s`.
  - The Quality variant adds the note "Quality model · usually 10–30 s".
- **Insufficient evidence:**
  - Message: "The documents don't contain enough to answer this."
  - Actions: [Rephrase]. Sources are still listed.
- **No evidence:**
  - Message: "No relevant documents found."
  - Actions: [Upload documents] and [Rephrase].
- **Error turn:**
  - The message in a bordered region with a red left edge, then [Try again] and, where useful,
    [Ask with Fast].
  - "Details ▸" reveals the error code and request id.
- **Below 1024 px:**
  - The history rail is hidden behind "History".
  - Sources open as a right sheet (or a bottom sheet below 768 px) via the [Sources (4)] button.
- **Model picker:**

  ```text
  ┌ Model ────────────────────────────────┐
  │ ✓ Fast        Default · local         │
  │   Quality     Slower, more accurate   │
  │               · local                 │
  │   ─ Not enabled for this workspace    │  (disabled, with admin link)
  └───────────────────────────────────────┘
  ```

## 4. Knowledge Base (`/w/:slug/knowledge`)

```text
Knowledge Base                                                          [■ Upload documents]
[ Documents ] [ Review (2) ]
[Filter loaded documents…]  Trust: [All ▾]  Status: [All ▾]                    Showing 50 of ≥128
┌──────────────────────────────┬──────────────┬────────────┬────────┬───────────┬────┐
│ Name                         │ Status       │ Trust      │ Chunks │ Uploaded  │    │
├──────────────────────────────┼──────────────┼────────────┼────────┼───────────┼────┤
│ ▤ travel-policy-2026.md 4 KB │ ● Ready      │ ‹Clean›    │ 3      │ 2 min ago │ ⋯  │
│ ▤ office-notice.md     1 KB  │ ● Ready      │ ‹Flagged›  │ 1      │ 1 h ago   │ ⋯  │
│ ▤ handbook.md         12 KB  │ ◌ Processing │ —          │ —      │ just now  │ ⋯  │
│ ▤ old.txt              2 KB  │ ● Failed ⓘ   │ —          │ —      │ 1 d ago   │ ⋯  │
└──────────────────────────────┴──────────────┴────────────┴────────┴───────────┴────┘
                                   [Load more]
```

- **Row height:** 44 px. Rows are clickable and open the detail panel.
- **Row menu** (`⋯`): View details; Retry processing; Re-index; Approve; Quarantine; Copy document
  ID; ── ; Delete… (red).
- **Drop overlay:** fills the content area with a 2 px dashed orange border and the text "Drop .txt
  or .md files to upload".

### Upload dialog (560 px)

```text
┌ Upload documents ─────────────────────────────────────── ✕ ┐
│ ┌ - - - - - - - - - - - - - - - - - - - - - - - - - - - ┐  │
│   Drag files here or [Choose files]                        │
│   .txt, .md, .markdown · UTF-8 · up to 10 MB each          │
│ └ - - - - - - - - - - - - - - - - - - - - - - - - - - - ┘  │
│ handbook.md          ▮▮▮▮▮▮▮▯▯▯  70%                       │
│ policy.md            ✓ Uploaded · Queued for processing    │
│ scan.pdf             ✕ Unsupported type (.pdf)             │
│ huge.txt             ✕ Too large (14 MB, max 10 MB)        │
│                                              [Done]        │
└────────────────────────────────────────────────────────────┘
```

### Document detail panel (480 px, right)

```text
┌ travel-policy-2026.md ─────────────────────────────── ✕ ┐
│ ‹Clean›  ● Ready                          [Re-index] ⋯   │
│ Summary                                                  │
│   Type text/markdown · 4.2 KB · SHA-256 3fa1…c2 ⧉        │
│   Uploaded by Priya S. · 26 Nov 2026 10:14               │
│ Processing                                               │
│   Attempts 1 · Chunks 3 · Updated 10:14                  │
│ Index                                     [Check index]  │
│   Complete · 3 of 3 vectors · bge-small-en-v1.5          │
│ Trust                                                    │
│   Screened by ingestion · 10:14 · screen-v1              │
│   0 instruction-like sentences · 0 flagged chunks        │
│   [Approve] [Quarantine]   (tenant:update, by state)     │
│ Preview                                                  │
│   Previewing document text isn't available yet.          │
│   [Ask about this document]                              │
│ ──────────────────────────────────────────────────────── │
│ [Delete document…] (red text button)                     │
└──────────────────────────────────────────────────────────┘
```

### Review tab

```text
[ Documents ] [ Review (2) ]                                       ⋯ Re-index workspace…
[ Flagged ] [ Quarantined ]
┌───────────────────────────┬────────────────────────────────────┬─────────────┬───────────────────────┐
│ office-notice.md          │ 2 instruction-like sentences,      │ Priya · 1 h │ [Approve] [Quarantine]│
│                           │ 1 chunk                            │             │                       │
└───────────────────────────┴────────────────────────────────────┴─────────────┴───────────────────────┘
Keyboard: J/K move · A approve · Q quarantine
```

## 5. Activity (`/w/:slug/activity`)

```text
Activity
[Action contains…] Outcome: [All ▾] Resource: [All ▾] Actor: [Anyone ▾]  From [date] To [date]
┌──────────────┬────────────┬──────────────────────────┬──────────────┬─────────┬───────────────┬───────────┐
│ Time         │ Actor      │ Action                   │ Resource     │ Outcome │ IP            │ Request   │
├──────────────┼────────────┼──────────────────────────┼──────────────┼─────────┼───────────────┼───────────┤
│ 10:21:04     │ Daniel K.  │ Document trust changed   │ document 3fa…│ ● OK    │ 10.0.0.4      │ 7c1a… ⧉   │
│ ▾ previous: flagged → new: approved · session 9b2… · Firefox 142                                         │
│ 10:14:33     │ Priya S.   │ Document uploaded        │ document 3fa…│ ● OK    │ 10.0.0.7      │ 1e9d… ⧉   │
└──────────────┴────────────┴──────────────────────────┴──────────────┴─────────┴───────────────┴───────────┘
                                         [Load more]
```

## 6. Settings (`/w/:slug/settings/*`)

```text
Settings / Workspace
┌ Profile        ┐ ┌ Workspace ───────────────────────────────────────────────┐
│ Workspace    ◂ │ │ Name             [Acme Ops_____________]  [Save]         │
│ Members        │ │ URL              acme-ops (can't be changed)             │
│ API keys       │ │ Plan · status    free · active                           │
│ Models         │ ├ Models ───────────────────────────────────────────────────┤
│ Security       │ │ Quality model                                       ( ●) │
└────────────────┘ │ Members can choose the Quality model for hard questions. │
  200px subnav     │ It is slower (about 10–30 s) and limited per workspace.  │
                   │ External providers   Local only                          │
                   └──────────────────────────────────────────────────────────┘
```

**Members:**

```text
Settings / Members                                                      [■ Invite member]
[ Members ] [ Invitations (1) ]
│ Name           │ Email              │ Role        │ Status │ Joined   │    │
│ Daniel K.      │ daniel@acme.test   │ Owner       │ Active │ 12 Nov   │    │
│ Priya S.       │ priya@acme.test    │ [Member ▾]  │ Active │ 14 Nov   │ ⋯  │ (⋯: Remove…)
```

**Invite dialog, then the one-time link:**

```text
┌ Invite member ───────────────── ✕ ┐   ┌ Invitation created ─────────────────────── ✕ ┐
│ Email [_______________________]   │   │ Share this link with alex@acme.test.         │
│ Role  [Member ▾]                  │   │ [https://nexus…/invite?token=•••••] [Copy]    │
│               [Cancel] [■ Invite] │   │ This link is shown once and expires on 3 Dec. │
└───────────────────────────────────┘   │                                    [Done]    │
                                        └──────────────────────────────────────────────┘
```

**API keys**, with the one-time secret dialog:

```text
┌ API key created ──────────────────────────────────────────┐
│ Copy this key now. You won't be able to see it again.     │
│ [••••••••••••••••••••••••••••••••••••]  [Copy]            │
│ ☐ I've stored this key securely                           │
│                                  [■ Done] (enabled by ☐)  │
└───────────────────────────────────────────────────────────┘
```

The dialog has no ✕ button and doesn't close on outside click; Esc asks "Close without copying?".

**Models** (read-only):

```text
│ Alias   │ Tier    │ Provider │ Model         │ Max output │ Available                     │
│ local   │ Fast    │ Local    │ llama3.2:3b   │ 512        │ ● Yes                         │
│ quality │ Quality │ Local    │ qwen3:14b     │ 512        │ ○ Not enabled (Workspace ▸)   │
Routes are configured by your Nexus operator.
```

## 7. System pages

`/403`, `/404` and `/session-expired` use the centered card layout: an icon, a title, one sentence
and one action ("Back to Overview" / "Sign in again").
