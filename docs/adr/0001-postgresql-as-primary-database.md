# PostgreSQL as the single primary database

We use PostgreSQL 16+ as the single primary database for the whole system: business tables (control plane), LangGraph checkpoints (`AsyncPostgresSaver`), the transactional outbox, and every MCP server's own schema (including pgvector + full-text search for the knowledge MCP). It is the only authoritative store; Redis 7 is used for cache, rate limiting, Celery, SSE fan-out, Streams and locks but is never the source of truth, and MinIO stores large files. This keeps on-premise operations to one stateful database while covering vector search, JSONB, recursive CTEs for session lineage and transactional outbox in one engine.

## Considered Options

- A separate vector database (e.g. Qdrant/Milvus) for RAG: rejected for the first version because pgvector + FTS hybrid retrieval is sufficient at the target scale (tens of millions of chunks) and avoids another stateful service to operate on-premise.
- A separate database per microservice: rejected for the first version; logical isolation is done with one schema per owning service on a single instance, so services can be split onto separate instances later without changing ownership boundaries.
