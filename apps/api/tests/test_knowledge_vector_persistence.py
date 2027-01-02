"""Offline tests for KnowledgeEmbedding schema, VectorType, and ON CONFLICT persistence (G.3.4.3.1.2)."""

from __future__ import annotations

import math
from pathlib import Path
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, UniqueConstraint, bindparam
from sqlalchemy.dialects import postgresql

from app.models.knowledge import KnowledgeChunk, KnowledgeEmbedding, VectorType
from app.services.embeddings.base import (
    EmbeddingError,
    RECOMMENDED_EMBEDDING_DIMENSION,
    RECOMMENDED_GEMINI_EMBEDDING_MODEL,
)
from app.services.embeddings.persistence import (
    EmbeddingTenantMismatchError,
    has_compatible_embedding,
    persist_chunk_embedding,
)


def _make_chunk(
    *,
    org_id: uuid.UUID | None = None,
    source_id: uuid.UUID | None = None,
    version_id: uuid.UUID | None = None,
) -> KnowledgeChunk:
    return KnowledgeChunk(
        id=uuid.uuid4(),
        organization_id=org_id or uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(),
        source_id=source_id or uuid.uuid4(),
        source_version_id=version_id or uuid.uuid4(),
        chunk_index=0,
        content="Sample chunk text",
        token_estimate=4,
        content_hash="a" * 64,
    )


def _session_with_results(*scalar_results: object | None) -> AsyncMock:
    session = AsyncMock()
    mocks = []
    for val in scalar_results:
        r = MagicMock()
        r.scalar_one_or_none.return_value = val
        mocks.append(r)
    session.execute = AsyncMock(side_effect=mocks)
    session.add = MagicMock()
    session.flush = AsyncMock()
    return session


def test_vector_type_compiles_cast_and_round_trips() -> None:
    vt = VectorType(1536)
    assert vt.get_col_spec() == "vector(1536)"

    # Verify bind_expression emits explicit PostgreSQL CAST(... AS vector(1536)) for asyncpg safety
    expr = vt.bind_expression(bindparam("vec", value=[0.1, 0.2], type_=vt))
    compiled = str(expr.compile(dialect=postgresql.dialect()))
    assert "CAST(" in compiled
    assert "vector(1536)" in compiled

    bind = vt.bind_processor(None)
    result = vt.result_processor(None, None)
    assert bind(None) is None
    assert result(None) is None
    encoded = bind([0.5, -0.25, 0.75])
    assert encoded == "[0.5,-0.25,0.75]"
    assert result(encoded) == (0.5, -0.25, 0.75)


def test_embedding_schema_constraints_and_composite_fk() -> None:
    names = {c.name for c in KnowledgeEmbedding.__table__.constraints if c.name}
    assert "uq_ke_chunk_provider_model_dim" in names
    assert "fk_ke_chunk_version_source_org" in names
    assert "ck_ke_dimension_matches_column" in names
    assert "ck_ke_provider_non_empty" in names
    assert "ck_ke_model_non_empty" in names

    chunk_uniques = {
        c.name for c in KnowledgeChunk.__table__.constraints if isinstance(c, UniqueConstraint)
    }
    assert "uq_kc_id_version_source_org" in chunk_uniques

    fk = next(
        c
        for c in KnowledgeEmbedding.__table__.constraints
        if isinstance(c, ForeignKeyConstraint) and c.name == "fk_ke_chunk_version_source_org"
    )
    assert [col.name for col in fk.columns] == [
        "chunk_id",
        "source_version_id",
        "source_id",
        "organization_id",
    ]
    assert fk.ondelete == "CASCADE"

    check = next(
        c
        for c in KnowledgeEmbedding.__table__.constraints
        if isinstance(c, CheckConstraint) and c.name == "ck_ke_dimension_matches_column"
    )
    assert "1536" in str(check.sqltext)


def test_migration_defines_pgvector_hnsw_cosine_and_rls() -> None:
    path = (
        Path(__file__).resolve().parent.parent
        / "alembic"
        / "versions"
        / "20270102_2145_a0b1c2d3e4f5_add_knowledge_embeddings_pgvector.py"
    )
    src = path.read_text(encoding="utf-8")
    assert 'down_revision = "f9a0b1c2d3e4"' in src
    assert "CREATE EXTENSION IF NOT EXISTS vector" in src
    assert "EMBEDDING_DIMENSION = 1536" in src
    assert "vector({EMBEDDING_DIMENSION})" in src
    assert "USING hnsw (embedding vector_cosine_ops)" in src
    assert "WITH (m = 16, ef_construction = 64)" in src
    assert "ALTER TABLE knowledge_embeddings ENABLE ROW LEVEL SECURITY" in src
    assert "REVOKE ALL ON knowledge_embeddings FROM anon, authenticated" in src
    assert "DROP INDEX IF EXISTS ix_ke_embedding_hnsw_cosine" in src


@pytest.mark.asyncio
async def test_persist_valid_embedding_uses_on_conflict_returning() -> None:
    chunk = _make_chunk()
    inserted_row = KnowledgeEmbedding(
        id=uuid.uuid4(),
        organization_id=chunk.organization_id,
        source_id=chunk.source_id,
        source_version_id=chunk.source_version_id,
        chunk_id=chunk.id,
        embedding_provider="gemini",
        embedding_model=RECOMMENDED_GEMINI_EMBEDDING_MODEL,
        embedding_dimension=RECOMMENDED_EMBEDDING_DIMENSION,
        normalization="l2",
        embedding=tuple([1.0 / math.sqrt(RECOMMENDED_EMBEDDING_DIMENSION)] * RECOMMENDED_EMBEDDING_DIMENSION),
    )
    session = _session_with_results(chunk, inserted_row)
    row = await persist_chunk_embedding(
        session,
        organization_id=chunk.organization_id,
        source_id=chunk.source_id,
        source_version_id=chunk.source_version_id,
        chunk_id=chunk.id,
        embedding_provider="gemini",
        embedding_model=RECOMMENDED_GEMINI_EMBEDDING_MODEL,
        vector=[2.0] * RECOMMENDED_EMBEDDING_DIMENSION,
    )
    assert row is inserted_row
    # Confirm second execute statement compiles to PostgreSQL INSERT ... ON CONFLICT DO NOTHING ... RETURNING
    insert_stmt = session.execute.await_args_list[1].args[0]
    compiled_sql = str(insert_stmt.compile(dialect=postgresql.dialect()))
    assert "ON CONFLICT" in compiled_sql
    assert "DO NOTHING" in compiled_sql
    assert "RETURNING" in compiled_sql


@pytest.mark.asyncio
async def test_persist_conflict_returns_existing_without_overwriting() -> None:
    chunk = _make_chunk()
    existing = KnowledgeEmbedding(
        id=uuid.uuid4(),
        organization_id=chunk.organization_id,
        source_id=chunk.source_id,
        source_version_id=chunk.source_version_id,
        chunk_id=chunk.id,
        embedding_provider="gemini",
        embedding_model=RECOMMENDED_GEMINI_EMBEDDING_MODEL,
        embedding_dimension=RECOMMENDED_EMBEDDING_DIMENSION,
        normalization="l2",
        embedding=tuple([0.0] * 1535 + [1.0]),
    )
    # 1) chunk lookup, 2) ON CONFLICT DO NOTHING -> None (lost race), 3) fallback SELECT -> existing
    session = _session_with_results(chunk, None, existing)
    row = await persist_chunk_embedding(
        session,
        organization_id=chunk.organization_id,
        source_id=chunk.source_id,
        source_version_id=chunk.source_version_id,
        chunk_id=chunk.id,
        embedding_provider="gemini",
        embedding_model=RECOMMENDED_GEMINI_EMBEDDING_MODEL,
        vector=[1.0] * RECOMMENDED_EMBEDDING_DIMENSION,
    )
    assert row is existing
    assert session.execute.await_count == 3


@pytest.mark.asyncio
async def test_persist_rejects_invalid_dim_nan_inf_zero_and_cross_tenant() -> None:
    chunk = _make_chunk()
    empty_session = _session_with_results()

    with pytest.raises(EmbeddingError):
        await persist_chunk_embedding(
            empty_session,
            organization_id=chunk.organization_id,
            source_id=chunk.source_id,
            source_version_id=chunk.source_version_id,
            chunk_id=chunk.id,
            embedding_provider="gemini",
            embedding_model=RECOMMENDED_GEMINI_EMBEDDING_MODEL,
            vector=[1.0, 2.0],
        )

    for bad_vec in (
        [0.0] * RECOMMENDED_EMBEDDING_DIMENSION,
        [float("nan")] + [0.0] * (RECOMMENDED_EMBEDDING_DIMENSION - 1),
        [float("inf")] + [0.0] * (RECOMMENDED_EMBEDDING_DIMENSION - 1),
    ):
        with pytest.raises(EmbeddingError):
            await persist_chunk_embedding(
                empty_session,
                organization_id=chunk.organization_id,
                source_id=chunk.source_id,
                source_version_id=chunk.source_version_id,
                chunk_id=chunk.id,
                embedding_provider="gemini",
                embedding_model=RECOMMENDED_GEMINI_EMBEDDING_MODEL,
                vector=bad_vec,
            )

    for override in (
        {"organization_id": uuid.uuid4()},
        {"source_id": uuid.uuid4()},
        {"source_version_id": uuid.uuid4()},
    ):
        s = _session_with_results(chunk)
        params = dict(
            organization_id=chunk.organization_id,
            source_id=chunk.source_id,
            source_version_id=chunk.source_version_id,
            chunk_id=chunk.id,
            embedding_provider="gemini",
            embedding_model=RECOMMENDED_GEMINI_EMBEDDING_MODEL,
            vector=[1.0] * RECOMMENDED_EMBEDDING_DIMENSION,
        )
        params.update(override)
        with pytest.raises(EmbeddingTenantMismatchError):
            await persist_chunk_embedding(s, **params)

    s_compat = _session_with_results(None)
    assert (
        await has_compatible_embedding(
            s_compat,
            organization_id=chunk.organization_id,
            chunk_id=chunk.id,
            embedding_provider="gemini",
            embedding_model="gemini-embedding-001",
        )
        is False
    )
