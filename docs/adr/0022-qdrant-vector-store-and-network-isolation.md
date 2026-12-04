# ADR-0022: Qdrant as the vector store: network isolation, split keys and hardening (P0a)

- **Status:** Accepted (P0a, 2026-11-23). Supersedes ADR-0003 for vector storage; pgvector stays
  installed (migrations unchanged) but no new code uses it for retrieval.
- **Date:** 2026-11-23

## Context
The re-planned platform is local-first and zero-cost (decisions D1–D8, Task 4A). D1 selects a
self-hosted Qdrant as the only production vector store. Qdrant's own security guide states that a
self-deployed instance is unsecured by default (no API key, TLS off, binds to all interfaces) and
that it should run without root, with a read-only root filesystem and without outbound network
access, because the snapshot-recovery API can be abused for server-side request forgery
(https://qdrant.tech/documentation/security/). The `is_tenant` payload index is a storage
optimisation, not access control (https://qdrant.tech/documentation/manage-data/multitenancy/).

P0a adds only the infrastructure, configuration, readiness and security proof. Retrieval, the
tenant-aware gateway, embeddings and providers come later.

## Decision

### 1. Image
`qdrant/qdrant:v1.20.2-unprivileged@sha256:f60765106f26981dabc593d88fe4d0c8138893442c7c59d62257390891b65277`
from Docker Hub only: the multi-architecture index (amd64 `42df1a0f…c368`, arm64
`3bbf3b26…7c5a`), verified 2026-11-23 by hashing the registry manifests. The image runs as
`1000:1000` and pre-creates `/qdrant/storage` and `/qdrant/snapshots` owned by that user. Compose
and CI use the identical reference (test C5); the integration tests read it from Compose.

### 2. Network
- Qdrant joins only `qdrant_net`, declared `internal: true`: no route out (snapshot-recovery
  SSRF blocked) and no host port publishing. It has **no `ports:`** entry.
- `api` and `worker` join both `qdrant_net` and the default network, so they reach Qdrant at
  `http://qdrant:6333` and keep outbound access for future external providers.
- `beat` and `migrate` never join `qdrant_net` and get no Qdrant settings.
- Consequence: a backend run directly on the host (`uv run nexus api`) cannot reach Qdrant. P0a
  requires the containerised `app` profile whenever Qdrant is configured; host-run development
  leaves `NEXUS_QDRANT_URL` unset. A debug override that publishes `127.0.0.1:6333` would be a
  separate, approved change.

### 3. Keys: the API reads, the worker writes
- Qdrant gets `QDRANT__SERVICE__API_KEY` (admin) and `QDRANT__SERVICE__READ_ONLY_API_KEY`, both
  mandatory (`${…:?}`: Compose refuses to render without them) and generated independently.
- The **api** receives only the read-only key; the **worker** receives the admin key. Every
  future mutation (indexing, deletion, re-indexing, snapshots) is a worker operation.
- `NEXUS_QDRANT_ACCESS` (`read_only` | `admin`) is an operator-declared **label**. The API refuses
  to start with `admin` (`create_app`) and the worker with anything but `admin`
  (`nexus worker`, checked before Celery starts because exceptions in Celery signal handlers are
  only logged). This catches mis-wiring; **it does not prove a key's permission level.**
- **Proof comes from the server:** the integration suite proves the read-only key is refused
  every mutation and the admin key can do everything the worker needs (P1, P2), and
  `scripts/verify_qdrant_deployment.sh` proves it again for the keys actually deployed (P3),
  together with an admin-key absence check on the api's environment (compared by SHA-256).
- A read-only key can list and download snapshots (a full export of a collection). That is read
  access, which the API holds anyway; it cannot create, delete or recover snapshots.

### 4. Container hardening
`read_only: true`, `tmpfs: [/tmp]`, `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]`,
named volumes `qdrant_storage:/qdrant/storage` and `qdrant_snapshots:/qdrant/snapshots`,
`QDRANT_INIT_FILE_PATH=/tmp/.qdrant-initialized` (recovery-mode marker on tmpfs; recovery mode is
off by default) and `QDRANT__TELEMETRY_DISABLED=true`. No memory limit is set without evidence
(see the resource baseline). Verified at runtime: uid 1000, volumes owned by 1000, the root
filesystem refuses writes, CapEff/CapPrm 0, NoNewPrivs 1, snapshots work (R1–R5).

### 5. Readiness
`nexus.core.vectorstore` is the only module that imports `qdrant_client` (import-linter
contract plus an AST unit test; ruff's banned-api cannot express it because `src/nexus/core/**`
ignores TID251). When `NEXUS_QDRANT_URL` is set, the container registers `QdrantCheck`, which
lists collections with the process's own key: the API's `/readyz` authenticates with the
read-only key and the worker's `nexus.system.dependency_check` with the admin key. Unset, M0
readiness is unchanged. Errors expose only the exception type.

Qdrant's `/healthz`, `/livez`, `/readyz` and `/` answer without a key (recorded by test I4);
data endpoints, `/metrics` and `/telemetry` require one. The Compose healthcheck (a bash TCP
probe; the image has no curl/wget) only proves the port is listening: `up --wait` is
**startup**, the authenticated checks are **readiness**.

### 6. TLS
Local and CI Compose use plain HTTP on the isolated internal network. Staging and production
settings reject any non-`https://` Qdrant URL. **Network isolation does not replace TLS** in a
deployed environment: keys travel in the `api-key` header. Server-side TLS
(`QDRANT__SERVICE__ENABLE_TLS` and certificates) is configured when a deployment exists; P0a has
none. The client's "API key over an insecure connection" warning is suppressed only outside
staging/production.

### 7. Versions
`qdrant-client>=1.20,<2` (1.20.0 locked). The client checks compatibility as "major versions
match and the minor difference is at most 1"; we keep server and client on the same minor and
disable the client's background version probe at construction (startup must not depend on
Qdrant). Test I8 asserts the pinned versions.

### 8. IDF (capability only)
Tenant-scoped IDF (`params.idf.corpus`, `models.IdfCorpusParams`) works on v1.20.2: corpus
scoping keeps one tenant's scores unchanged when another tenant writes, while the default
shard-wide IDF moves them; an empty corpus does not fall back to shard-wide statistics; the
parameter is rejected without the IDF modifier (I7). Making tenant-scoped IDF mandatory waits
for the retrieval-quality comparison with global IDF in the evaluation milestone.

## Consequences
- One more stateful service to back up (`qdrant_snapshots`, or the `qdrant_storage` volume while
  stopped). Restores only to the same or next minor Qdrant version.
- Tenant isolation in Qdrant will rest entirely on the future gateway's mandatory tenant filter
  plus text loaded from PostgreSQL under RLS; the index never authorises (test I6).
- The API's readiness depends on Qdrant when it is configured, even before retrieval exists.
- Image size grows (qdrant-client brings grpcio, numpy, protobuf, httpx[http2], portalocker).

## Alternatives considered
- **pgvector only (ADR-0003):** superseded by D1 (Qdrant features: sparse vectors, IDF scoping,
  per-tenant HNSW; one dedicated store).
- **Standard root image:** rejected; the unprivileged image works with every control above.
- **Publishing 6333 on 127.0.0.1:** rejected; nothing outside api/worker needs Qdrant.
- **One key for both processes:** rejected; request handling must never hold mutation rights.
- **JWT RBAC:** not needed yet; it scopes per collection and has no payload-value claim, so it
  could not replace the tenant filter anyway.
