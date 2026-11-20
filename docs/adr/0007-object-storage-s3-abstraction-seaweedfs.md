# ADR-0007: S3 object storage abstraction; SeaweedFS replaces MinIO for local development

- **Status:** Accepted (implemented in M0). Amends decision #7 of the implementation plan.
- **Date:** 2026-11-21

## Context
Uploaded originals and large artifacts must live outside PostgreSQL (smaller backups, no blob I/O on
the database). Production targets Amazon S3. The approved plan named **MinIO** as the local
S3-compatible server. During M0, the official MinIO images (`minio/minio` on Docker Hub,
`quay.io/minio/minio`) turned out to be **no longer publicly pullable**. The alternatives were
evaluated and SeaweedFS was approved by the project owner.

## Decision
- Application code depends only on the `ObjectStorage` protocol (`nexus.core.storage`):
  - methods: `put`, `get`, `stream`, `head`, `exists`, `delete` (idempotent), presigned
    GET/PUT URLs, `check`;
  - object keys are validated: no `..` or empty segments, no leading or trailing `/`,
    conservative character set, at most 1024 bytes.
- There is one implementation, `S3ObjectStorage` (aioboto3). It is configured purely via
  `NEXUS_S3_*` variables: endpoint unset for AWS, explicit credentials or the default AWS
  credential chain (IAM role / IRSA).
  - It uses a separate presign client, so presigned URLs can target a public endpoint
    (`NEXUS_S3_PUBLIC_ENDPOINT_URL`, e.g. `localhost:8333`) while the app talks to an internal
    one (`seaweedfs:8333`).
- **Local dev / CI: SeaweedFS 4.50** (Apache-2.0) with its S3 gateway and authentication enabled.
  Two identities are generated at container start from environment variables:
  - `admin`, used only by the one-off bucket-init job;
  - `nexus-app`, with Read/Write/List/Tagging scoped to the application bucket only.
- There is no filesystem storage backend in the application. An in-memory fake exists only in the
  test suite.
- A single **contract test suite** runs against both the in-memory fake (unit) and real SeaweedFS
  (integration), so the fake cannot drift from S3 semantics.

## Consequences
- Swapping SeaweedFS for MinIO, AWS S3 or another S3 server is a configuration change.
- Verified against SeaweedFS: missing objects map to `ObjectNotFoundError`, deleting a missing key
  is not an error, presigned GET/PUT work, wrong credentials are rejected, and streaming is
  chunked.
- Presigned PUT cannot enforce a maximum size (an S3 limitation). M3 verifies the size via `head`
  after upload, or uses presigned POST.
- SeaweedFS's S3 emulation may differ from AWS in edge cases (see the risks below).

## Why SeaweedFS 4.50 specifically
- **Availability:** the image is pullable from Docker Hub (`chrislusf/seaweedfs`) and actively
  maintained. 4.50 was pinned instead of `latest` (4.54 at the time) so that every developer and
  CI run uses the same server.
- **License:** Apache-2.0. No AGPL obligations (unlike Garage or MinIO) for a dev/test dependency.
- **Verified before adoption** (probe on 2026-11-21, then the M0 integration suite):
  - SigV4 authentication is enforced; wrong credentials are rejected.
  - Bucket-scoped identities work: the app key cannot create buckets.
  - Missing objects return `404`/`NoSuchKey`; deleting a missing key returns success.
  - Presigned GET and PUT work; user metadata and content-type round-trip.
  - A `/healthz` endpoint (for the Compose healthcheck) and `weed shell` (for idempotent bucket
    creation) are available.
- **Footprint:** a single container, about 150 MB RAM idle.

## Remaining compatibility risks (SeaweedFS vs. AWS S3)
SeaweedFS passing the contract suite proves our *client code* is correct against *an* S3
implementation. It does not prove AWS behaves identically. Known gaps the local setup does not
exercise:

| Area | Risk | Mitigation |
|---|---|---|
| Addressing style | Dev uses path-style (`NEXUS_S3_FORCE_PATH_STYLE=true`). AWS prefers virtual-hosted style; path-style is legacy there. | Production sets `NEXUS_S3_FORCE_PATH_STYLE=false`; this is verified in the AWS gate. |
| Region / SigV4 scope | SeaweedFS accepts any region in the signature; AWS rejects a mismatched region (`AuthorizationHeaderMalformed` / 301). | `NEXUS_S3_REGION` must equal the bucket region; the gate runs in the target region. |
| Authorization model | SeaweedFS identities (`Read:<bucket>` etc.) are not IAM. A dev pass says nothing about the production IAM policy. | The gate runs with the production IAM role (IRSA/instance profile, no static keys) and a least-privilege bucket policy, and also checks that denied actions are denied. |
| Encryption at rest | The plan requires SSE (SSE-S3 or SSE-KMS). SeaweedFS's SSE support differs, and our code sends no SSE headers today. | Rely on bucket default encryption in AWS. If SSE-KMS is used, verify KMS permissions (GetObject also needs `kms:Decrypt`). |
| Checksums | Recent botocore sends flexible checksums (CRC32) by default; third-party servers vary in support. It works with SeaweedFS 4.50, but upgrades of either side can break it. | Pin the server version. Covered by the AWS gate. |
| Presigned URLs with temporary credentials | With IAM role credentials, a presigned URL dies when the session token expires, even if `expires_in` is longer. | Keep `NEXUS_S3_PRESIGN_TTL_SECONDS` well below credential lifetime; test in the gate. |
| Untested features | Multipart upload, byte-range GET, versioning, lifecycle rules, object lock, Public Access Block, CORS for browser uploads. | These must be tested against AWS when they are first used (multipart/range in M3, CORS in M8). |
| Limits | AWS limits user metadata to 2 KB and single PUT to 5 GB; SeaweedFS limits differ. | Size checks in M3; multipart for large files. |
| Supply chain | The image is pinned by tag, not digest; Docker Hub tags are mutable. | Pin by digest before the first production release. |

## Production gate: real AWS S3 integration testing (required)
Before the first production deployment, and before M3 (ingestion) is signed off, the
`ObjectStorageContract` suite and the presign tests **must be run against a real AWS S3 bucket**
with:
1. the production region;
2. the production IAM role, not static keys;
3. virtual-hosted addressing;
4. default bucket encryption enabled;
5. Block Public Access on.

Additional negative checks: a forbidden action is denied, and a wrong-region client fails. The run
must be recorded (date, commit, bucket/region) in the release checklist.

The test suite currently targets SeaweedFS only. Making the suite target-configurable (an opt-in
marker reading `NEXUS_TEST_S3_*` variables) is a small follow-up, to be scheduled by the project
owner before M3 sign-off. Creating the AWS account, bucket and role is an external action that
requires explicit approval.

## Alternatives considered
- **Frozen MinIO image (bitnamilegacy):** unmaintained, from a third-party legacy repository, so a
  supply-chain risk.
- **Garage:** extra cluster/key setup, narrower S3 coverage.
- **RustFS:** promising but pre-1.0.
- **Local filesystem backend:** rejected by requirement (it would mask S3 semantics).
