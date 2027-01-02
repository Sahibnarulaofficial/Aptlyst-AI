"""Add pgvector-backed knowledge_embeddings table (Stage G.3.4.3.1).

Revision ID: a0b1c2d3e4f5
Revises: f9a0b1c2d3e4
Create Date: 2027-01-02 21:45:00.000000

Note:
- Requires `pgvector` extension (available as 0.8.2 in development Supabase PG 17.11).
- Proposed dimension: 1536 (MRL-truncated `gemini-embedding-001`, L2-normalized).
- Index: HNSW (`vector_cosine_ops`, m=16, ef_construction=64).
- Does NOT modify or rewrite applied migration `f9a0b1c2d3e4`.
- NOT applied remotely in G.3.4.3.1.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "a0b1c2d3e4f5"
down_revision = "f9a0b1c2d3e4"
branch_labels = None
depends_on = None

EMBEDDING_DIMENSION = 1536


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.create_unique_constraint(
        "uq_kc_id_version_source_org",
        "knowledge_chunks",
        ["id", "source_version_id", "source_id", "organization_id"],
    )

    op.execute(
        f"""
        CREATE TABLE knowledge_embeddings (
            id UUID PRIMARY KEY NOT NULL,
            organization_id UUID NOT NULL,
            source_id UUID NOT NULL,
            source_version_id UUID NOT NULL,
            chunk_id UUID NOT NULL,
            embedding_provider VARCHAR(64) NOT NULL,
            embedding_model VARCHAR(128) NOT NULL,
            embedding_dimension INTEGER NOT NULL,
            normalization VARCHAR(32) NOT NULL DEFAULT 'l2',
            embedding vector({EMBEDDING_DIMENSION}) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_ke_chunk_provider_model_dim
                UNIQUE (chunk_id, embedding_provider, embedding_model, embedding_dimension),
            CONSTRAINT fk_ke_chunk_version_source_org
                FOREIGN KEY (chunk_id, source_version_id, source_id, organization_id)
                REFERENCES knowledge_chunks (id, source_version_id, source_id, organization_id)
                ON DELETE CASCADE,
            CONSTRAINT ck_ke_dimension_matches_column
                CHECK (embedding_dimension = {EMBEDDING_DIMENSION}),
            CONSTRAINT ck_ke_provider_non_empty
                CHECK (length(btrim(embedding_provider)) > 0),
            CONSTRAINT ck_ke_model_non_empty
                CHECK (length(btrim(embedding_model)) > 0)
        )
        """
    )

    op.create_index(
        "ix_ke_org_model_version",
        "knowledge_embeddings",
        ["organization_id", "embedding_model", "source_version_id"],
    )
    op.execute(
        """
        CREATE INDEX ix_ke_embedding_hnsw_cosine
        ON knowledge_embeddings
        USING hnsw (embedding vector_cosine_ops)
        WITH (m = 16, ef_construction = 64)
        """
    )

    op.execute("ALTER TABLE knowledge_embeddings ENABLE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL ON knowledge_embeddings FROM anon, authenticated")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_ke_embedding_hnsw_cosine")
    op.drop_index("ix_ke_org_model_version", table_name="knowledge_embeddings")
    op.drop_table("knowledge_embeddings")
    op.drop_constraint("uq_kc_id_version_source_org", "knowledge_chunks", type_="unique")
    # Note: pgvector extension is intentionally NOT dropped on downgrade to avoid
    # breaking any other extension consumers.
