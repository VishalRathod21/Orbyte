"""Document management (task G2.1): upload, list, read metadata and soft-delete.

The original bytes go to object storage through the ``ObjectStorage`` interface; PostgreSQL holds
metadata only, under forced row-level security (migration 0013). Chunking, embeddings, retrieval
and answers are later milestones and nothing here anticipates them.
"""
