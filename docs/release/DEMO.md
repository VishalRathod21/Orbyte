# Orbyte: how to give a demo

Two things can be shown: the **live** product on the public-demo profile, and the
**pre-recorded** approval demonstration. Say which is which; the product does too.

No public Orbyte site exists yet. Until one does, a demo runs on your own machine
([deployment.md](../deployment.md), "Local production-like run", or the
[runbook](../amd64-runbook.md)).

## Before you start

- The stack is up and healthy, and the model has answered once (the first answer after a start
  loads the model and takes longer).
- You are signed in as a workspace owner. Sign-up is closed for everyone else; invite people
  from Settings → Members and pass them the link.
- Use only documents you are free to show. Plain text or Markdown, up to 10 MiB.

## The live journey (about five minutes)

1. **Landing page.** Signed out, open `/`. It explains the product and calls no API.
2. **Sign in**, and land in the workspace.
3. **Knowledge Base.** Upload one or two short documents. Each shows "Queued", then "Ready"
   within a few seconds, and "Clean" once screened.
4. **Ask.** Ask something a document answers. The answer appears with numbered sources; open one
   to see the passage it came from. Expect 8 to 25 seconds on two CPU cores.
5. **Ask something the documents do not cover.** Orbyte says it has no evidence instead of
   making something up. This is the point of the product; show it.
6. **Quarantine** a document from its menu, and ask again: it is no longer used.
7. **Activity.** The audit log shows what you just did.
8. **Settings.** Members and invitations, API keys (shown once), retention.
9. **Agents.** An agent that answers from documents runs live.

## The approval demonstration (pre-recorded)

- Tool-using agents with approval and resume need a larger model than the demo profile can
  hold, so they are **not live** on the public-demo profile.
- The Agents section of the landing page and the Approvals view both say so, and link to a
  recording: `/demo/approval-demonstration.webm` (about three minutes).
- The recording is one continuous take in real time, made on a large-memory workstation with
  `qwen3:14b`, and labelled as pre-recorded on every frame. It shows one request approved (the
  tool runs once) and one rejected (the tool never runs).
- Never present it as live.

## Things not to promise

- That approvals work on the public demo.
- Fast answers under load: the model handles one request at a time.
- PDF or office documents.
- That document screening stops prompt injection.
- That this is a hosted service: Orbyte is software you run yourself.
