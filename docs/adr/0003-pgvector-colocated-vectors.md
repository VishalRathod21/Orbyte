# ADR-0003: pgvector in PostgreSQL instead of a dedicated vector database

- **Status:** Superseded in part by ADR-0022 (Qdrant is the vector store; the pgvector
  extension stays provisioned and migrations are unchanged)
- **Date:** 2026-11-21

## Context
Hybrid retrieval needs vector similarity, keyword search, tenant and ACL filters, and document
metadata, ideally applied in one consistent query. A separate vector database means dual writes,
eventual consistency between metadata and vectors, and a second system to secure and operate.

## Decision
Store embeddings (`text-embedding-3-small`, 1536-d) in PostgreSQL using **pgvector ≥ 0.8** with HNSW
indexes, next to the relational data and `tsvector` full-text columns. The `vector` extension is
created by the superuser bootstrap (pgvector is not a trusted extension), and migration `0001`
verifies that it exists.

## Consequences
- A single query can apply RLS, the ACL filter, vector search, keyword search and RRF fusion.
- One database to back up. Transactional consistency between documents and chunks.
- pgvector 0.8 iterative index scans mitigate the low recall of HNSW combined with selective
  filters.
- Escape hatch if scale demands it: partition by tenant, or move to a dedicated vector store
  behind the knowledge module's interface.

## Alternatives considered
- **Pinecone / Qdrant / Weaviate:** rejected for now (dual-write consistency, extra operations,
  no measured need).
