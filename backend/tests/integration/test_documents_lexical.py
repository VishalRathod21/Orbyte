# ruff: noqa: F811 - pytest fixtures imported from the shared trust test module
"""Exact-term (lexical) retrieval against real PostgreSQL (migration 0019, G3.5 follow-up).

``repository.lexical_search`` runs as ``nexus_app`` in a tenant context, exactly as the retriever
calls it. Covered: the rarity-weighted share, tenant isolation (row-level security), the
exclusion of quarantined, deleted and not-ready documents, hostile terms, the index, and the
end-to-end API fields (``hop``, ``found_by``) with the first hop left intact.
"""

from __future__ import annotations

import uuid

import pytest

from nexus.core.tenancy import TenantDatabase
from nexus.modules.documents import repository as repo
from nexus.modules.documents.retrieval import EXTRA_SLOTS, lexical_terms
from tests.integration.conftest import PostgresInfo
from tests.integration.gateway_support import superuser
from tests.integration.helpers import tctx
from tests.integration.mgmt_support import Org
from tests.integration.test_documents_ingestion import (  # noqa: F401 - shared fixtures
    upload,
    worker_app,
)
from tests.integration.test_documents_trust import (  # noqa: F401 - shared fixtures
    _gc,
    client,
    no_auto_publish,
    org,
    other,
    ready,
    review,
)
from tests.integration.test_rag_api import ask, infra, models_file, upstream  # noqa: F401

MODEL, DIM = "fake-hash-v1", 64
CODENAMES = (
    "## Project codenames\n\nThe loading dock scanner is Project Tidewater. "
    "The warehouse battery swap station is Project Saltmarsh. "
    "The visitor badge printer is Project Calder.\n"
)
OWNERS = (
    "## Budget owners\n\nTidewater: budget owner Imre Olsen. "
    "Saltmarsh: budget owner Amara Quist. Calder: budget owner Petra Vance.\n"
)
PARKING = "## Parking\n\nVisitors park in the east car park and sign in at the warehouse gate.\n"


async def search(
    db: TenantDatabase, org: Org, query: str, *, limit: int = 5, have: list[uuid.UUID] | None = None
) -> list[repo.LexicalHit]:
    who = "member" if "member" in org.accounts else "owner"
    async with db.scoped(tctx(org.tenant_id, org[who].user_id)) as session:
        return await repo.lexical_search(
            session, lexical_terms(query), limit=limit, have=have or [],
            embedding_model=MODEL, embedding_dim=DIM,
        )  # fmt: skip


async def test_a_rare_name_finds_its_passage_and_common_words_weigh_little(
    org: Org, app_db: TenantDatabase
) -> None:
    codenames = uuid.UUID(ready(org, CODENAMES, name="codenames.md"))
    owners = uuid.UUID(ready(org, OWNERS, name="owners.md"))
    parking = uuid.UUID(ready(org, PARKING, name="parking.md"))

    hits = await search(app_db, org, "Who is the budget owner of Saltmarsh?")
    by_document = {h.document_id: h.share for h in hits}
    # Both passages naming Saltmarsh are found; the one that also has "budget owner" leads.
    assert hits[0].document_id == owners
    assert by_document[owners] > by_document[codenames] > 0
    assert parking not in by_document
    assert all(0 < h.share <= 1 for h in hits)

    # A shared, common word alone gives a small share; the rare phrase gives a large one.
    station = await search(app_db, org, "Which project is the warehouse battery swap station?")
    shares = {h.document_id: h.share for h in station}
    assert station[0].document_id == codenames
    assert shares[codenames] > 2 * shares.get(parking, 0.0)

    # A term found nowhere counts in full: asking about something absent never scores high.
    absent = await search(app_db, org, "Who owns the Zephyrine quantum budget?")
    assert all(h.share < 0.5 for h in absent)
    assert await search(app_db, org, "Zephyrine Quillfeather") == []


async def test_the_share_of_chunks_already_retrieved_is_reported(
    org: Org, app_db: TenantDatabase, migrated_postgres: PostgresInfo
) -> None:
    ready(org, CODENAMES, name="codenames.md")
    parking = uuid.UUID(ready(org, PARKING, name="parking.md"))
    async with superuser(migrated_postgres) as su:
        chunk = await su.fetchval(
            "SELECT id FROM document_chunks WHERE document_id = $1 LIMIT 1", parking
        )
    hits = await search(app_db, org, "warehouse battery swap station", limit=1, have=[chunk])
    assert len(hits) == 2  # the best match, plus the chunk we said we already have
    assert hits[0].share > hits[1].share
    assert hits[1].chunk_id == chunk


async def test_lexical_search_never_crosses_workspaces(
    org: Org, other: Org, app_db: TenantDatabase
) -> None:
    ready(other, OWNERS, name="owners.md", who="owner")
    mine = uuid.UUID(ready(org, PARKING, name="parking.md"))
    # The other workspace's rare name is invisible here, and absent from this workspace's counts.
    assert await search(app_db, org, "Saltmarsh budget owner Amara Quist") == []
    found = await search(app_db, org, "visitors warehouse gate")
    assert {h.document_id for h in found} == {mine}
    theirs = await search(app_db, other, "visitors warehouse gate")
    assert theirs == []


async def test_a_document_that_is_not_ready_is_not_found(
    org: Org, app_db: TenantDatabase, no_auto_publish: None
) -> None:
    pending = upload(org, "member", content=OWNERS, name="pending.md")  # never ingested
    assert pending
    assert await search(app_db, org, "Saltmarsh") == []


async def test_quarantine_and_deletion_remove_a_document_from_lexical_results(
    org: Org, app_db: TenantDatabase
) -> None:
    owners = ready(org, OWNERS, name="owners.md")
    codenames = ready(org, CODENAMES, name="codenames.md")
    both = await search(app_db, org, "Saltmarsh")
    assert {str(h.document_id) for h in both} == {owners, codenames}

    assert review(org, owners, "quarantine").status_code == 200
    assert {str(h.document_id) for h in await search(app_db, org, "Saltmarsh")} == {codenames}
    assert review(org, owners, "approve", who="owner").status_code == 200
    assert len(await search(app_db, org, "Saltmarsh")) == 2

    assert org.delete(f"/v1/documents/{codenames}", "member").status_code == 204
    assert {str(h.document_id) for h in await search(app_db, org, "Saltmarsh")} == {owners}


async def test_terms_are_bound_values_and_odd_ones_are_ignored(
    org: Org, app_db: TenantDatabase
) -> None:
    ready(org, OWNERS, name="owners.md")
    hostile = ["saltmarsh'); DROP TABLE document_chunks; --", "a & b", "x:*", "!", "", "é", "A"]
    async with app_db.scoped(tctx(org.tenant_id, org["member"].user_id)) as session:
        assert (
            await repo.lexical_search(
                session, hostile, limit=5, embedding_model=MODEL, embedding_dim=DIM
            )
            == []
        )
        mixed = await repo.lexical_search(
            session, [*hostile, "saltmarsh"], limit=5, embedding_model=MODEL, embedding_dim=DIM
        )
    assert len(mixed) == 1  # only the plain word was searched; the table is still there
    assert len(await search(app_db, org, "Saltmarsh")) == 1


async def test_the_index_exists_and_the_query_can_use_it(
    org: Org, migrated_postgres: PostgresInfo
) -> None:
    ready(org, OWNERS, name="owners.md")
    async with superuser(migrated_postgres) as su:
        definition = await su.fetchval(
            "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' "
            "AND indexname = 'ix_document_chunks_content_fts'"
        )
        assert definition is not None
        assert "USING gin" in definition
        assert "to_tsvector('simple'::regconfig, content)" in definition
        async with su.transaction():
            await su.execute("SET LOCAL enable_seqscan = off")
            plan = await su.fetch(
                "EXPLAIN SELECT id FROM document_chunks "
                "WHERE to_tsvector('simple', content) @@ to_tsquery('simple', 'saltmarsh')"
            )
    assert "ix_document_chunks_content_fts" in "\n".join(r[0] for r in plan)


def test_the_api_reports_how_each_passage_was_found_and_keeps_the_first_hop(org: Org) -> None:
    for name, content in (("codenames.md", CODENAMES), ("owners.md", OWNERS), ("p.md", PARKING)):
        ready(org, content, name=name)
    question = "Who is the budget owner of the warehouse battery swap station?"

    for limit in (1, 2, 5):
        body = ask(org, question, mode="retrieve", limit=limit).json()
        citations = body["citations"]
        first = citations[:limit]
        # The first `limit` passages are the vector search's own, best first, unchanged.
        assert all((c["hop"], c["found_by"]) == (1, "semantic") for c in first)
        assert [c["score"] for c in first] == sorted((c["score"] for c in first), reverse=True)
        # Anything after them is a linked addition, of a document not already present.
        extra = citations[limit:]
        assert len(extra) <= EXTRA_SLOTS
        for c in extra:
            assert c["found_by"] == "lexical" or c["hop"] == 2
            assert c["document_id"] not in {f["document_id"] for f in first}
        assert [c["label"] for c in citations] == [f"S{i + 1}" for i in range(len(citations))]


@pytest.mark.parametrize("setting", ["rag_lexical", "rag_second_hop"])
def test_the_options_are_settings_and_default_on(setting: str) -> None:
    from nexus.core.config import Settings

    assert Settings.model_fields[setting].default is True
