# Nexus product documentation (G2.14)

**Nexus — your private AI knowledge workspace.** This folder specifies the product and its
frontend. It is grounded in the implemented backend.

| Document | Contents |
|---|---|
| [PRD.md](PRD.md) | Vision, problems, use cases, differentiators, MVP scope and exclusions, expansion |
| [personas.md](personas.md) | Four personas mapped to the backend roles and permissions |
| [research-references.md](research-references.md) | Glean, Onyx, Dify, AnythingLLM, LibreChat, Linear, Vercel (Geist) and Raycast: patterns, relevance, what to avoid, with sources |
| [information-architecture.md](information-architecture.md) | Navigation, workspace switcher, command menu, routes, responsive behaviour, role-based visibility |
| [screen-specifications.md](screen-specifications.md) | Every MVP screen: content, actions, states, errors and permissions |
| [wireframes.md](wireframes.md) | Low-fidelity layouts for every MVP screen, dialog and state |
| [user-journeys.md](user-journeys.md) | Ten end-to-end journeys with API calls and states |
| [api-contract.md](api-contract.md) | The real `/v1` API mapped to features, and the backend gaps BD-1 to BD-12 |
| [design-system.md](design-system.md) | Tokens (dark and light, verified contrast), typography, spacing, components, accessibility |
| [frontend-architecture.md](frontend-architecture.md) | Stack, structure, routing, API client, session, state, streaming seam, testing, deployment, security |
| [frontend-roadmap.md](frontend-roadmap.md) | G2.15–G2.19 with acceptance criteria, then the B-milestones that depend on backend gaps |

Decision record: [ADR-0036](../adr/0036-frontend-architecture.md) (a static React SPA behind a
same-origin proxy; it supersedes the Next.js choice in plan §6.6).

Implementation (G2.15 onwards): [docs/frontend.md](../frontend.md) covers setup, commands, the
session and cross-tab protocol, and browser support. Where implementation corrected these
specifications, the change is marked **G2.15** in the affected document.
