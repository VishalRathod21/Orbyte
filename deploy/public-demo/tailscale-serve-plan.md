# Private Tailscale Serve rehearsal: plan and configuration

**Status on 2026-12-05: blocked at the tailnet.** The owner approved public exposure, and both
commands were then tried once on the workstation. Tailscale refused both:

```
> tailscale funnel --bg --https=443 http://127.0.0.1:8088
Funnel is not enabled on your tailnet.
To enable, visit:
  https://login.tailscale.com/f/funnel?node=<node id>

> tailscale serve --bg --https=443 http://127.0.0.1:8088
Serve is not enabled on your tailnet.
To enable, visit:
  https://login.tailscale.com/f/serve?node=<node id>
```

Nothing is served or exposed. This is a tailnet setting that only a tailnet administrator can
change, in a browser; it was not worked around. **What the administrator has to do:** run the
funnel command above on the workstation, open the link it prints while signed in as a tailnet
administrator, accept (this turns on HTTPS certificates and adds the `funnel` node attribute to
the tailnet policy), then run the command again. Orbyte is already waiting on
`http://127.0.0.1:8088` in proxy mode, with this machine's `ts.net` name as its public host. Then
work through the steps below from an outside connection before publishing the address.

The rest of this page is the plan as written before that attempt.

**What is already on the workstation** (found on 2026-12-05 by read-only commands; nothing was
changed): the Tailscale client is installed (version 1.104.6, since 2026-11-10), its service is
running and signed in to an existing tailnet. `tailscale serve status` and `tailscale funnel
status` both answer "No serve config", and this machine does not have the `funnel` attribute. So
nothing is served or exposed today, and no account or download is needed for this plan.

Also read, the same way, without changing anything:

| Prerequisite | State on 2026-12-05 |
|---|---|
| Client signed in and online | yes |
| MagicDNS | on (the tailnet has a DNS suffix) |
| HTTPS certificates for the tailnet | **not enabled for Serve or Funnel.** An earlier version of this page said "already enabled", inferred from the node's capabilities. That was wrong: both commands are refused (see the status above). |
| `funnel` attribute on this machine | **absent**: Funnel cannot be turned on without a policy change |
| Unattended mode | **already on** (the client keeps running with nobody logged in) |
| Other devices in the tailnet | 8. **Every one of them could open the site while Serve is on.** |
| Host ports 443, 8088, 8443 | free |

An
earlier version of this plan and of the campaign report assumed Tailscale was absent; that was
wrong.

The purpose is to answer four open questions **privately**, visible only to devices in your own
tailnet, before anything is reachable from the internet.

Tailscale commands and quotations are from Tailscale's documentation as read on 2026-12-05
(links at the end). Where the documentation is silent, this plan says so and the rehearsal
measures it. Check `tailscale serve --help` on the installed version before typing a command.

## What the local rehearsal already settled

Done on this workstation with a stand-in TLS proxy instead of Tailscale
(`docs/reports/milestone-7-3/README.md`, section 14):

- Orbyte's web container works in **proxy mode** behind a TLS-terminating proxy on the host
  (outside check 119 of 119, five browser tests).
- With that proxy passing `X-Forwarded-For`, each visitor's own address reaches the site, a forged
  header is not believed, and the sign-in rate limit applies per visitor.
- A streamed answer arrives as a stream through the proxy.

What it could not settle is how **Tailscale's** proxy behaves. That is this plan.

## Open questions for the rehearsal

| # | Question | Why it matters | What the documentation says |
|---|---|---|---|
| Q1 | Does Serve pass the visitor's address to an HTTP backend (`X-Forwarded-For`), and from which address does the backend see the connection? | Rate limits and the audit log use it. Without it every visitor shares one address and one sign-in limit. | Not documented. Only identity headers are described, and for Funnel: "Funnel traffic, which is publicly available, does not include identity headers." The documented way to get the source address is the PROXY protocol, for TCP forwarding only. |
| Q2 | Which `Host` header does the backend receive? | The web container refuses any name other than `NEXUS_PUBLIC_HOST`. | Not documented. |
| Q3 | Do streamed answers (server-sent events) arrive as a stream? Any request time or size limit? | Ask streams its answer; uploads go up to 10 MiB; a model answer may take minutes. | Not documented. |
| Q4 | Does Serve reach a Docker Desktop container published on `127.0.0.1`? Does it keep running with nobody logged in? | The stack is Docker Desktop on Windows. | Tested on Linux only: "both Docker and Tailscale Serve work on other operating systems". "The Tailscale client runs within the user login session by default"; unattended mode exists (`tailscale set --unattended=true`). |

## Two ways to connect Tailscale to the web container

**Mode A, HTTP proxy (try first).** Tailscale terminates TLS and proxies plain HTTP to the web
container, which runs in `proxy` mode. Tailscale obtains and renews the certificate.

```
visitor --HTTPS--> tailscaled (this machine) --HTTP--> 127.0.0.1:8088 --> web (proxy mode) --> api
```

- Documented constraint: "only `http://127.0.0.1` is supported for proxies."
- Depends on Q1 and Q2.

**Mode B, TCP forwarding with the PROXY protocol (fallback if Q1 fails).** Documented for
Serve and Funnel: `--tls-terminated-tcp=<port>` with `--proxy-protocol=<version>`, which hands the
backend the original source address. The web container's nginx does not accept the PROXY protocol
today; using this mode would need a change to the web image's configuration, which is a product
change and is **not** proposed here. It is listed so the choice is known.

**Mode C, raw TCP to the web container's own TLS listener** (`--tcp=443`, web in the fully
rehearsed `terminate` mode with certificate files from `tailscale cert`). Then "you are
responsible for renewing the certificate" (90 days), and every visitor arrives from one address.
A fallback of last resort.

## Settings for Mode A

In `<ORBYTE_HOME>\settings.env` (from `settings.env.example`):

```
NEXUS_PUBLIC_HOST=<machine>.<tailnet>.ts.net
NEXUS_PUBLIC_ORIGIN=https://<machine>.<tailnet>.ts.net
NEXUS_WEB_TLS_MODE=proxy
NEXUS_WEB_BIND_ADDRESS=127.0.0.1
NEXUS_WEB_HTTP_PORT=8088
NEXUS_WEB_HTTPS_PORT=8443
NEXUS_WEB_TRUSTED_PROXIES=<the address Q1 finds; on Docker Desktop expect the edge network's gateway>
NEXUS_WEB_HSTS_MAX_AGE=300
```

`NEXUS_WEB_TRUSTED_PROXIES` must name only the address the tunnel's connections arrive from. It
decides whose `X-Forwarded-For` is believed. In the local rehearsal that address was the Docker
network's gateway, which is also what any other program on this workstation would appear as:
keep the site bound to `127.0.0.1` so that only local programs can reach it at all.

## The rehearsal, step by step

Stop at the first step that fails and report it. Steps 1 to 3 need approval (last section).

1. **Account and client (owner): already present.** Confirm which plan the existing tailnet is
   on (the free Personal plan is "only suitable for non-commercial use") and that you are happy
   for this machine's name to become public: with HTTPS enabled, "machine names and the tailnet
   DNS name will be published on a public ledger" (Certificate Transparency). Rename the machine
   first if not.
2. **HTTPS: must be enabled by a tailnet administrator** (the link the refused command prints, or
   the admin console's DNS page: MagicDNS, then HTTPS Certificates, Enable HTTPS). **Do not add the `funnel` node
   attribute yet.** Without it Funnel cannot be turned on by mistake.
3. **Start Orbyte locally** with `orbyte-demo.ps1 start` and the Mode A settings. Check
   `http://127.0.0.1:8088/_web/healthz` answers on this machine.
4. **Serve, tailnet-only.** Per the documented syntax (HTTPS on 443 is the default listener):
   ```
   tailscale serve --bg --https=443 http://127.0.0.1:8088
   tailscale serve status
   ```
   The status must say the address is available "within your tailnet" only. "If the most recent
   command to configure the port was `serve`, then the port will be completely private."
5. **From a second device in your tailnet** (a phone with the Tailscale app is enough), open
   `https://<machine>.<tailnet>.ts.net`:
   - the landing page loads with a valid certificate (Q4);
   - sign in, upload a small document, ask a question: the answer appears word by word (Q3);
   - upload a file close to 10 MiB (Q3).
6. **Read what the web container saw** (Q1, Q2), on the workstation:
   ```
   docker logs --since 10m orbyte-web-1
   ```
   Each line has `client_ip`. Compare it with the second device's tailnet address
   (`tailscale ip -4` on that device).
   - `client_ip` is the device's address: Q1 passes; note the address the connection itself came
     from and set `NEXUS_WEB_TRUSTED_PROXIES` to exactly that.
   - `client_ip` is always the same local address: Tailscale did not pass the visitor's address
     in a form the web container accepts. Decide between accepting one shared sign-in limit for
     the demo, or Mode B (a product change).
   - Requests answered `421`: the `Host` header is not the configured name (Q2); record what it
     was.
7. **Run the outside check from the workstation** against the tailnet name:
   `python scripts\verify_web.py https://<machine>.<tailnet>.ts.net` (no `--http-port`).
8. **Sign out of Windows** (not shut down) and repeat step 5 from the second device (Q4).
   Tailscale's unattended mode is already on, so the tunnel should stay; whether Docker Desktop
   keeps the stack running with nobody logged in is the question this step answers.
9. **Turn Serve off** when done: `tailscale serve --https=443 off`, then `tailscale serve status`.

Only after steps 4 to 8 pass, and only with a separate approval: add the `funnel` attribute to
the tailnet policy, run `tailscale funnel --bg --https=443 http://127.0.0.1:8088`, and run the
public acceptance matrix (section 9 of the campaign report). Funnel's documented limits: ports
443, 8443 and 10000 only; "subject to non-configurable bandwidth limits"; "currently in beta".
Turn it off with `tailscale funnel --https=443 off`.

## What to record

For the report: the Tailscale version, the output of `tailscale serve status`, the `client_ip`
values and the connection's source address, the `Host` header result, time to first word and to
the full answer, the large upload's result, the outside check's count, and the signed-out result.
No auth key, cookie or token belongs in the record.

## Actions that need the owner's approval before this plan starts

No account creation and no download are needed: the client and a tailnet already exist.

1. Using the existing tailnet for this purpose at all (your decision: it is your account, and
   other devices in it would be able to open the site while Serve is on).
2. Running `tailscale serve` (tailnet-only exposure of the web container). The first HTTPS use
   of this machine's name issues a certificate for it, which publishes the name in Certificate
   Transparency logs.
3. Separately, later: the `funnel` policy attribute and `tailscale funnel` (public exposure).

(MagicDNS is on. HTTPS certificates, Serve and Funnel still have to be enabled by a tailnet
administrator.)

## Sources (Tailscale documentation, read 2026-12-05)

- `tailscale serve` command: https://tailscale.com/kb/1242/tailscale-serve
- `tailscale funnel` command: https://tailscale.com/kb/1311/tailscale-funnel
- Serve: https://tailscale.com/kb/1312/serve
- Funnel: https://tailscale.com/kb/1223/funnel
- Enabling HTTPS: https://tailscale.com/kb/1153/enabling-https
- Unattended mode on Windows: https://tailscale.com/kb/1088/run-unattended
- Serve with Docker: https://tailscale.com/docs/solutions/host-private-server-docker
- Pricing (Personal plan): https://tailscale.com/pricing
