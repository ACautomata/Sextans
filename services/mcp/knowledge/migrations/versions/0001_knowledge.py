"""Create mcp_knowledge corpus, document, chunk and retrieval_log tables."""

from __future__ import annotations

from alembic import op

revision = "0001_knowledge"
down_revision = None
branch_labels = None
depends_on = None


class KnowledgeSchemaRevision:
    """Knowledge corpus, document, chunk and retrieval log tables."""

    def upgrade(self) -> None:
        op.execute(
            """
            DO $$
            BEGIN
                CREATE EXTENSION IF NOT EXISTS vector;
            EXCEPTION
                WHEN insufficient_privilege THEN
                    IF NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
                        RAISE;
                    END IF;
            END
            $$
            """
        )
        op.execute(
            """
            CREATE TABLE IF NOT EXISTS mcp_knowledge.corpus (
                id uuid PRIMARY KEY,
                tenant_id uuid NOT NULL,
                name text NOT NULL,
                source_type text NOT NULL
                    CHECK (source_type IN ('literature', 'patent', 'internal_report')),
                visibility text NOT NULL DEFAULT 'tenant'
                    CHECK (visibility IN ('tenant', 'restricted')),
                allowed_roles text[] NOT NULL DEFAULT '{}',
                document_count integer NOT NULL DEFAULT 0,
                created_at timestamptz NOT NULL,
                updated_at timestamptz NOT NULL,
                CONSTRAINT corpus_tenant_name_key UNIQUE (tenant_id, name)
            )
            """
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS corpus_tenant_idx ON mcp_knowledge.corpus (tenant_id)"
        )
        op.execute(
            """
            CREATE TABLE IF NOT EXISTS mcp_knowledge.document (
                id uuid PRIMARY KEY,
                tenant_id uuid NOT NULL,
                corpus_id uuid NOT NULL REFERENCES mcp_knowledge.corpus (id),
                title text NOT NULL,
                authors text,
                year integer,
                identifier text,
                source_url text,
                object_key text,
                file_hash text NOT NULL,
                status text NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'parsed', 'indexed', 'failed', 'archived')),
                version integer NOT NULL DEFAULT 1,
                metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
                created_at timestamptz NOT NULL,
                updated_at timestamptz NOT NULL,
                CONSTRAINT document_tenant_corpus_hash_key UNIQUE (tenant_id, corpus_id, file_hash)
            )
            """
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS document_tenant_corpus_status_idx "
            "ON mcp_knowledge.document (tenant_id, corpus_id, status)"
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS document_tenant_identifier_idx "
            "ON mcp_knowledge.document (tenant_id, identifier)"
        )
        op.execute(
            """
            CREATE TABLE IF NOT EXISTS mcp_knowledge.chunk (
                id uuid PRIMARY KEY,
                tenant_id uuid NOT NULL,
                document_id uuid NOT NULL REFERENCES mcp_knowledge.document (id) ON DELETE CASCADE,
                corpus_id uuid NOT NULL REFERENCES mcp_knowledge.corpus (id),
                chunk_index integer NOT NULL,
                content text NOT NULL,
                locator jsonb NOT NULL DEFAULT '{}'::jsonb,
                token_count integer NOT NULL,
                embedding vector(1024),
                embedding_model text,
                tsv tsvector,
                metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
                created_at timestamptz NOT NULL,
                CONSTRAINT chunk_document_index_key UNIQUE (document_id, chunk_index)
            )
            """
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS chunk_tenant_corpus_idx "
            "ON mcp_knowledge.chunk (tenant_id, corpus_id)"
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS chunk_tsv_idx ON mcp_knowledge.chunk USING GIN (tsv)"
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS chunk_embedding_hnsw_idx ON mcp_knowledge.chunk "
            "USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)"
        )
        op.execute(
            """
            CREATE TABLE IF NOT EXISTS mcp_knowledge.retrieval_log (
                id uuid PRIMARY KEY,
                tenant_id uuid NOT NULL,
                query text NOT NULL,
                filters jsonb NOT NULL DEFAULT '{}'::jsonb,
                top_k integer NOT NULL,
                scores jsonb NOT NULL DEFAULT '[]'::jsonb,
                fallback text,
                duration_ms integer NOT NULL,
                created_at timestamptz NOT NULL
            )
            """
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS retrieval_log_tenant_created_idx "
            "ON mcp_knowledge.retrieval_log (tenant_id, created_at DESC)"
        )

    def downgrade(self) -> None:
        op.execute("DROP TABLE IF EXISTS mcp_knowledge.retrieval_log")
        op.execute("DROP TABLE IF EXISTS mcp_knowledge.chunk")
        op.execute("DROP TABLE IF EXISTS mcp_knowledge.document")
        op.execute("DROP TABLE IF EXISTS mcp_knowledge.corpus")


knowledge_schema_revision = KnowledgeSchemaRevision()
upgrade = knowledge_schema_revision.upgrade
downgrade = knowledge_schema_revision.downgrade
