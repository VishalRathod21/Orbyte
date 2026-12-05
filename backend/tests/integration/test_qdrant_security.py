"""Qdrant against the real pinned server, hardened exactly as in Compose (P0a; ADR-0022).

Covers the approved contract: authentication and real server-side permissions (I1-I3, P1, P2),
health endpoints (I4), the readiness check (I5), the tenant index is not authorization (I6),
tenant-scoped IDF (I7), versions (I8) and runtime hardening (R1-R5).

The raw client is used here on purpose (tests are outside the nexus.core.vectorstore boundary).
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from qdrant_client import QdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse

from nexus.core.container import Container
from nexus.core.health import run_checks
from nexus.core.vectorstore import QdrantCheck, create_qdrant_client
from tests.conftest import build_settings
from tests.integration.conftest import QdrantServer, compose_qdrant_image


def _name(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(4)}"


VECTOR = {"size": 4, "distance": "Cosine"}


def _admin_collection(server: QdrantServer, prefix: str = "perm") -> str:
    name = _name(prefix)
    with server.http(server.admin_key) as http:
        assert http.put(f"/collections/{name}", json={"vectors": VECTOR}).status_code == 200
        points = {
            "points": [
                {"id": 1, "vector": [0.1, 0.2, 0.3, 0.4], "payload": {"tenant_id": "a"}},
                {"id": 2, "vector": [0.4, 0.3, 0.2, 0.1], "payload": {"tenant_id": "b"}},
            ]
        }
        assert http.put(f"/collections/{name}/points?wait=true", json=points).status_code == 200
    return name


# ------------------------------------------------------------------------------- I1: no key


def test_i1_data_access_without_key_is_refused(qdrant: QdrantServer) -> None:
    name = _admin_collection(qdrant)
    with qdrant.http(None) as http:
        assert http.get("/collections").status_code == 401
        assert http.get(f"/collections/{name}").status_code == 401
        assert http.post(f"/collections/{name}/points/query", json={"limit": 1}).status_code == 401
        assert (
            http.put(f"/collections/{_name('nokey')}", json={"vectors": VECTOR}).status_code == 401
        )
        assert http.get("/metrics").status_code == 401
        assert http.get("/telemetry").status_code == 401
    with qdrant.http("wrong-key-" + secrets.token_hex(8)) as http:
        assert http.get("/collections").status_code == 401


# ------------------------------------------------------------- I2 / P1: read-only key cannot write


def test_p1_read_only_key_can_read(qdrant: QdrantServer) -> None:
    name = _admin_collection(qdrant)
    with qdrant.http(qdrant.read_only_key) as http:
        assert http.get("/collections").status_code == 200
        assert http.get(f"/collections/{name}").status_code == 200
        assert http.get(f"/collections/{name}/points/1").status_code == 200
        query = {"query": [0.1, 0.2, 0.3, 0.4], "limit": 2}
        assert http.post(f"/collections/{name}/points/query", json=query).status_code == 200
        assert http.post(f"/collections/{name}/points/count", json={}).status_code == 200


def test_p1_read_only_key_is_refused_every_mutation(qdrant: QdrantServer) -> None:
    name = _admin_collection(qdrant)
    tenant_a = {"must": [{"key": "tenant_id", "match": {"value": "a"}}]}
    point = {"points": [{"id": 9, "vector": [1, 0, 0, 0], "payload": {"tenant_id": "a"}}]}
    with qdrant.http(qdrant.read_only_key) as http:
        refused = {
            "create collection": http.put(f"/collections/{_name('ro')}", json={"vectors": VECTOR}),
            "create payload index": http.put(
                f"/collections/{name}/index",
                json={"field_name": "tenant_id", "field_schema": "keyword"},
            ),
            "upsert": http.put(f"/collections/{name}/points?wait=true", json=point),
            "set payload by filter": http.post(
                f"/collections/{name}/points/payload?wait=true",
                json={"payload": {"x": 1}, "filter": tenant_a},
            ),
            "delete by filter": http.post(
                f"/collections/{name}/points/delete?wait=true", json={"filter": tenant_a}
            ),
            "create snapshot": http.post(f"/collections/{name}/snapshots?wait=true"),
            "create full snapshot": http.post("/snapshots?wait=true"),
            "delete collection": http.delete(f"/collections/{name}"),
        }
    assert {op: r.status_code for op, r in refused.items()} == dict.fromkeys(refused, 403)
    with qdrant.http(qdrant.admin_key) as http:  # nothing changed
        assert http.post(f"/collections/{name}/points/count", json={}).json()["result"] == {
            "count": 2
        }


def test_p1_read_only_snapshot_access_matches_the_docs(qdrant: QdrantServer) -> None:
    """Read-only keys may list and download snapshots, but never create or delete them.

    Downloading a snapshot exports the collection; that is read access, which the API holds.
    """
    name = _admin_collection(qdrant)
    with qdrant.http(qdrant.admin_key) as admin:
        snap = admin.post(f"/collections/{name}/snapshots?wait=true").json()["result"]["name"]
    with qdrant.http(qdrant.read_only_key) as http:
        assert http.get(f"/collections/{name}/snapshots").status_code == 200
        assert http.get(f"/collections/{name}/snapshots/{snap}").status_code == 200
        assert http.delete(f"/collections/{name}/snapshots/{snap}?wait=true").status_code == 403


# ------------------------------------------------ I3 / P2 / R3: admin can do what the worker needs


def test_p2_admin_key_can_perform_every_worker_operation(qdrant: QdrantServer) -> None:
    name = _name("admin")
    tenant_a = {"must": [{"key": "tenant_id", "match": {"value": "a"}}]}
    with qdrant.http(qdrant.admin_key) as http:

        def ok(response: httpx.Response) -> dict[str, Any]:
            assert response.status_code == 200, response.text
            return dict(response.json())

        ok(http.put(f"/collections/{name}", json={"vectors": VECTOR}))
        ok(
            http.put(
                f"/collections/{name}/index?wait=true",
                json={"field_name": "tenant_id", "field_schema": "keyword"},
            )
        )
        points = [
            {"id": i, "vector": [1, 0, 0, i], "payload": {"tenant_id": t}}
            for i, t in enumerate(["a", "a", "b"], start=1)
        ]
        ok(http.put(f"/collections/{name}/points?wait=true", json={"points": points}))
        ok(
            http.post(
                f"/collections/{name}/points/payload?wait=true",
                json={"payload": {"deleted": True}, "filter": tenant_a},
            )
        )
        ok(http.post(f"/collections/{name}/points/delete?wait=true", json={"filter": tenant_a}))
        count = ok(http.post(f"/collections/{name}/points/count", json={"exact": True}))
        assert count["result"]["count"] == 1
        # R3: snapshots work on the read-only root filesystem (qdrant_snapshots volume).
        snap = ok(http.post(f"/collections/{name}/snapshots?wait=true"))["result"]["name"]
        listed = ok(http.get(f"/collections/{name}/snapshots"))["result"]
        assert snap in [s["name"] for s in listed]
        ok(http.delete(f"/collections/{name}/snapshots/{snap}?wait=true"))
        assert snap not in [
            s["name"] for s in ok(http.get(f"/collections/{name}/snapshots"))["result"]
        ]
        ok(http.delete(f"/collections/{name}"))


# ------------------------------------------------------------------------------- I4: health


def test_i4_health_endpoints_need_no_key_but_data_does(qdrant: QdrantServer) -> None:
    """Recorded behaviour (undocumented before P0a): liveness/readiness and `/` answer without a
    key. QdrantCheck never relies on this; it authenticates and lists collections."""
    for key in (None, qdrant.read_only_key, qdrant.admin_key):
        with qdrant.http(key) as http:
            for path in ("/healthz", "/livez", "/readyz", "/"):
                assert http.get(path).status_code == 200, (path, key is None)


# ----------------------------------------------------------------------- I5: readiness check


def _settings(server: QdrantServer, key: str, access: str, **overrides: Any) -> Any:
    return build_settings(
        qdrant_url=server.url, qdrant_api_key=key, qdrant_access=access, **overrides
    )


@pytest.mark.parametrize("role", ["read_only", "admin"])
async def test_i5_check_ready_with_each_correct_key(qdrant: QdrantServer, role: str) -> None:
    key = qdrant.read_only_key if role == "read_only" else qdrant.admin_key
    client = create_qdrant_client(_settings(qdrant, key, role))
    try:
        report = await run_checks([QdrantCheck(client)], timeout_seconds=10)
    finally:
        await client.close()
    assert report.ready, report


async def test_i5_check_not_ready_with_wrong_key(qdrant: QdrantServer) -> None:
    wrong = "wrong-key-" + secrets.token_hex(12)
    client = create_qdrant_client(_settings(qdrant, wrong, "read_only"))
    try:
        report = await run_checks([QdrantCheck(client)], timeout_seconds=10)
    finally:
        await client.close()
    assert not report.ready
    assert report.checks[0].error == "UnexpectedResponse"
    assert wrong not in str(report)


@asynccontextmanager
async def _silent_server() -> AsyncIterator[tuple[str, list[asyncio.StreamWriter]]]:
    """A local endpoint that accepts connections and never answers: (its URL, its connections)."""
    connections: list[asyncio.StreamWriter] = []

    async def hold(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connections.append(writer)
        try:
            await reader.read()  # takes the request and stays silent until the peer hangs up
        finally:
            writer.close()

    server = await asyncio.start_server(hold, "127.0.0.1", 0)
    try:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}", connections
    finally:
        server.close()
        for writer in connections:
            writer.close()
        await server.wait_closed()


async def test_i5_check_not_ready_when_unreachable_or_slow() -> None:
    key = "unreachable-key-" + secrets.token_hex(8)
    settings = build_settings(
        qdrant_url="http://127.0.0.1:1", qdrant_api_key=key, qdrant_access="read_only"
    )
    client = create_qdrant_client(settings)
    try:
        refused = await run_checks([QdrantCheck(client)], timeout_seconds=10)
    finally:
        await client.close()
    assert not refused.ready
    assert key not in str(refused)

    # Slow: the server takes the connection and never answers, so only the readiness timeout
    # can end the check. (A closed port does not do: Linux refuses the connection in well
    # under a millisecond, before even a 1 ms timeout, and the check then reports the refusal.)
    async with _silent_server() as (url, connections):
        slow = create_qdrant_client(
            build_settings(qdrant_url=url, qdrant_api_key=key, qdrant_access="read_only")
        )
        try:
            timed_out = await run_checks([QdrantCheck(slow)], timeout_seconds=0.5)
        finally:
            await slow.close()
        assert connections, "the check never reached the silent server"
    assert not timed_out.ready
    assert "timed out" in (timed_out.checks[0].error or "")
    assert key not in str(timed_out)


async def test_i5_container_check_against_real_server(qdrant: QdrantServer) -> None:
    container = await Container.create(_settings(qdrant, qdrant.read_only_key, "read_only"))
    try:
        qdrant_checks = [c for c in container.health_checks if c.name == "qdrant"]
        report = await run_checks(qdrant_checks, timeout_seconds=10)
    finally:
        await container.aclose()
    assert report.ready


# ------------------------------------------------------ I6: tenant index is not authorization


def test_i6_is_tenant_index_does_not_restrict_unfiltered_queries(qdrant: QdrantServer) -> None:
    """`is_tenant` only optimises storage. Isolation must come from the gateway's mandatory
    tenant filter (later milestone), never from the index (ADR-0022)."""
    client = qdrant.client(qdrant.admin_key)
    name = _name("tenancy")
    client.create_collection(
        name, vectors_config=models.VectorParams(size=4, distance=models.Distance.COSINE)
    )
    client.create_payload_index(
        name,
        "tenant_id",
        field_schema=models.KeywordIndexParams(
            type=models.KeywordIndexType.KEYWORD, is_tenant=True
        ),
        wait=True,
    )
    client.upsert(
        name,
        [
            models.PointStruct(id=i, vector=[1.0, 0.1 * i, 0.0, 0.0], payload={"tenant_id": t})
            for i, t in enumerate(["a", "a", "b", "b"], start=1)
        ],
        wait=True,
    )
    reader = qdrant.client(qdrant.read_only_key)
    unfiltered = reader.query_points(name, query=[1.0, 0.0, 0.0, 0.0], limit=10).points
    assert {p.payload["tenant_id"] for p in unfiltered if p.payload} == {"a", "b"}
    only_a = models.Filter(
        must=[models.FieldCondition(key="tenant_id", match=models.MatchValue(value="a"))]
    )
    filtered = reader.query_points(
        name, query=[1.0, 0.0, 0.0, 0.0], query_filter=only_a, limit=10
    ).points
    assert {p.payload["tenant_id"] for p in filtered if p.payload} == {"a"}


# ------------------------------------------------------------------------------- I7: IDF


TERM_SHARED, TERM_RARE = 1, 2


def _tenant(t: str) -> models.Filter:
    return models.Filter(
        must=[models.FieldCondition(key="tenant_id", match=models.MatchValue(value=t))]
    )


def _idf_collection(client: QdrantClient, modifier: models.Modifier | None) -> str:
    name = _name("idf")
    client.create_collection(
        name,
        vectors_config={},
        sparse_vectors_config={"text": models.SparseVectorParams(modifier=modifier)},
    )
    client.create_payload_index(
        name, "tenant_id", field_schema=models.PayloadSchemaType.KEYWORD, wait=True
    )
    # Tenant A: four documents; the shared term is in one of them, the rare term in another.
    docs = [
        (1, "a", [TERM_SHARED]),
        (2, "a", [TERM_RARE]),
        (3, "a", [3]),
        (4, "a", [4]),
    ]
    _put(client, name, docs)
    return name


def _put(client: QdrantClient, name: str, docs: list[tuple[int, str, list[int]]]) -> None:
    client.upsert(
        name,
        [
            models.PointStruct(
                id=pid,
                vector={"text": models.SparseVector(indices=terms, values=[1.0] * len(terms))},
                payload={"tenant_id": tenant},
            )
            for pid, tenant, terms in docs
        ],
        wait=True,
    )


def _scores(client: QdrantClient, name: str, idf: models.IdfParams | None) -> dict[int, float]:
    result = client.query_points(
        name,
        query=models.SparseVector(indices=[TERM_SHARED], values=[1.0]),
        using="text",
        query_filter=_tenant("a"),
        search_params=models.SearchParams(idf=idf) if idf is not None else None,
        limit=10,
    )
    return {int(p.id): p.score for p in result.points}


def test_i7_tenant_scoped_idf_isolates_scores_from_other_tenants(qdrant: QdrantServer) -> None:
    client = qdrant.client(qdrant.admin_key)
    name = _idf_collection(client, models.Modifier.IDF)
    corpus_a = models.IdfCorpusParams(corpus=_tenant("a"))  # (e) model exists in 1.20.0
    scoped_before = _scores(client, name, corpus_a)
    global_before = _scores(client, name, None)
    assert scoped_before == pytest.approx(global_before)  # only tenant A exists so far
    # Tenant B floods the shared term: its global document frequency rises sharply.
    _put(client, name, [(100 + i, "b", [TERM_SHARED]) for i in range(40)])
    scoped_after = _scores(client, name, corpus_a)
    global_after = _scores(client, name, None)
    explicit_global = _scores(client, name, models.IdfScope.GLOBAL)
    # (b) corpus scoping: tenant A's scores do not move when tenant B writes.
    assert scoped_after == pytest.approx(scoped_before)
    # Default (shard-wide) IDF: tenant B's data changes tenant A's scores.
    assert global_after[1] < global_before[1]
    assert explicit_global == pytest.approx(global_after)


def test_i7_empty_tenant_corpus_behaviour(qdrant: QdrantServer) -> None:
    """(c) A corpus filter matching no points does not fall back to shard-wide statistics."""
    client = qdrant.client(qdrant.admin_key)
    name = _idf_collection(client, models.Modifier.IDF)
    _put(client, name, [(100 + i, "b", [TERM_SHARED]) for i in range(10)])
    empty = models.IdfCorpusParams(corpus=_tenant("nobody"))
    scoped_empty = _scores(client, name, empty)
    global_scores = _scores(client, name, None)
    assert set(scoped_empty) == set(global_scores) == {1}  # same matching document
    assert scoped_empty[1] != pytest.approx(global_scores[1])  # but not the global statistics


def test_i7_idf_params_require_the_idf_modifier(qdrant: QdrantServer) -> None:
    """(d) IDF scoping on a sparse vector without the IDF modifier is rejected by the server."""
    client = qdrant.client(qdrant.admin_key)
    name = _idf_collection(client, None)
    with pytest.raises(UnexpectedResponse) as info:
        _scores(client, name, models.IdfCorpusParams(corpus=_tenant("a")))
    assert info.value.status_code == 400


def test_i7_raw_rest_shape_is_accepted(qdrant: QdrantServer) -> None:
    """(e) The documented REST shape, independent of the client models."""
    client = qdrant.client(qdrant.admin_key)
    name = _idf_collection(client, models.Modifier.IDF)
    body = {
        "query": {"indices": [TERM_SHARED], "values": [1.0]},
        "using": "text",
        "filter": {"must": [{"key": "tenant_id", "match": {"value": "a"}}]},
        "params": {"idf": {"corpus": {"must": [{"key": "tenant_id", "match": {"value": "a"}}]}}},
    }
    with qdrant.http(qdrant.read_only_key) as http:
        response = http.post(f"/collections/{name}/points/query", json=body)
    assert response.status_code == 200, response.text
    assert [p["id"] for p in response.json()["result"]["points"]] == [1]


# ------------------------------------------------------------------------------- I8: versions


def test_i8_server_and_client_versions_match_the_pin(qdrant: QdrantServer) -> None:
    with qdrant.http(qdrant.read_only_key) as http:
        server = http.get("/").json()["version"]
    client = importlib.metadata.version("qdrant-client")
    assert server == "1.20.2"
    # The client's own rule: same major, minor difference <= 1. We keep the minors equal.
    assert client.split(".")[:2] == server.split(".")[:2] == ["1", "20"]
    assert ":v1.20.2-unprivileged@sha256:" in compose_qdrant_image()


# ------------------------------------------------------------------------------- R1-R5: hardening


def test_r1_r5_runs_unprivileged_with_volumes_owned_by_1000(qdrant: QdrantServer) -> None:
    assert qdrant.exec("id", "-u") == (0, "1000")
    assert qdrant.exec("id", "-g") == (0, "1000")
    assert qdrant.exec("stat", "-c", "%u:%g", "/qdrant/storage") == (0, "1000:1000")
    assert qdrant.exec("stat", "-c", "%u:%g", "/qdrant/snapshots") == (0, "1000:1000")


def test_r2_root_filesystem_is_read_only(qdrant: QdrantServer) -> None:
    attrs = qdrant.container.get_wrapped_container().attrs["HostConfig"]
    assert attrs["ReadonlyRootfs"] is True
    code, output = qdrant.exec("touch", "/qdrant/should-fail")
    assert code != 0
    assert "Read-only file system" in output
    assert qdrant.exec("touch", "/tmp/ok")[0] == 0  # noqa: S108 - tmpfs stays writable
    assert qdrant.exec("touch", "/qdrant/storage/.write-probe")[0] == 0  # the volume too


def test_r4_no_capabilities_and_no_new_privileges(qdrant: QdrantServer) -> None:
    attrs = qdrant.container.get_wrapped_container().attrs["HostConfig"]
    assert attrs["CapDrop"] == ["ALL"]
    assert "no-new-privileges:true" in attrs["SecurityOpt"]
    code, status = qdrant.exec("grep", "-E", "^(CapEff|CapPrm|NoNewPrivs)", "/proc/self/status")
    assert code == 0
    fields = dict(line.split(":\t") for line in status.splitlines())
    assert fields == {"CapPrm": "0000000000000000", "CapEff": "0000000000000000", "NoNewPrivs": "1"}


def test_r_server_logs_contain_no_keys(qdrant: QdrantServer) -> None:
    stdout, stderr = qdrant.container.get_logs()
    logs = stdout.decode(errors="replace") + stderr.decode(errors="replace")
    assert qdrant.admin_key not in logs
    assert qdrant.read_only_key not in logs
    assert "Telemetry reporting disabled" in logs
