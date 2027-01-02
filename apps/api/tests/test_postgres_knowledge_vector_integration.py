"""Live PostgreSQL 17 + pgvector 0.8.2 integration tests (Stage G.3.4.3.1.3).

Runs ONLY against an isolated disposable PostgreSQL test database provided via
`PGVECTOR_TEST_URL`. Never connects to Supabase.

- When `REQUIRE_PGVECTOR_INTEGRATION_TESTS=1` (e.g. CI), missing or unreachable
  `PGVECTOR_TEST_URL` FAILS the test suite loudly instead of skipping.
- During ordinary offline unit runs, tests skip cleanly when `PGVECTOR_TEST_URL` is unset.
"""

from __future__ import annotations

import asyncio
import math
import os
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.chatbot import Chatbot, ChatbotStatus
from app.models.knowledge import (
    KnowledgeBase,
    KnowledgeBaseScope,
    KnowledgeChunk,
    KnowledgeEmbedding,
    KnowledgeSource,
    KnowledgeSourceType,
    KnowledgeSourceVersion,
)
from app.models.organization import Organization
from app.services.embeddings.base import RECOMMENDED_EMBEDDING_DIMENSION, RECOMMENDED_GEMINI_EMBEDDING_MODEL
from app.services.embeddings.persistence import persist_chunk_embedding

_REQUIRE = os.environ.get("REQUIRE_PGVECTOR_INTEGRATION_TESTS") == "1"
_TEST_URL = os.environ.get("PGVECTOR_TEST_URL", "").strip()


def _guard_test_url() -> str:
    if not _TEST_URL:
        if _REQUIRE:
            pytest.fail("REQUIRE_PGVECTOR_INTEGRATION_TESTS=1 but PGVECTOR_TEST_URL is unset.")
        pytest.skip("PGVECTOR_TEST_URL not set; skipping live pgvector integration tests.")
    if "supabase.co" in _TEST_URL.lower() or "supabase.com" in _TEST_URL.lower():
        pytest.fail("Refusing to run pgvector integration tests against a Supabase host.")
    return _TEST_URL


def _unit_vec(index: int, dim: int = RECOMMENDED_EMBEDDING_DIMENSION) -> list[float]:
    v = [0.0] * dim
    v[index % dim] = 1.0
    return v


async def _seed_chunk_hierarchy(session: AsyncSession) -> tuple[Organization, Chatbot, KnowledgeBase, KnowledgeSource, KnowledgeSourceVersion, KnowledgeChunk]:
    org = Organization(id=uuid.uuid4(), name=f"PGVec Test Org {uuid.uuid4().hex[:6]}")
    bot = Chatbot(id=uuid.uuid4(), organization_id=org.id, name="Test Bot", status=ChatbotStatus.draft)
    kb = KnowledgeBase(
        id=uuid.uuid4(),
        organization_id=org.id,
        name="Test KB",
        scope=KnowledgeBaseScope.chatbot,
        owner_chatbot_id=bot.id,
    )
    src = KnowledgeSource(
        id=uuid.uuid4(),
        organization_id=org.id,
        knowledge_base_id=kb.id,
        source_type=KnowledgeSourceType.manual_text,
        title="Test Doc",
    )
    ver = KnowledgeSourceVersion(
        id=uuid.uuid4(),
        organization_id=org.id,
        source_id=src.id,
        knowledge_base_id=kb.id,
        version_number=1,
    )
    chunk = KnowledgeChunk(
        id=uuid.uuid4(),
        organization_id=org.id,
        knowledge_base_id=kb.id,
        source_id=src.id,
        source_version_id=ver.id,
        chunk_index=0,
        content="Aptlyst AI test chunk",
        token_estimate=4,
        content_hash="a" * 64,
    )
    session.add_all([org, bot, kb, src, ver, chunk])
    await session.flush()
    return org, bot, kb, src, ver, chunk


@pytest.mark.asyncio
async def test_pgvector_round_trip_hnsw_and_cosine_ordering() -> None:
    url = _guard_test_url()
    engine = create_async_engine(url)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as session:
            # Verify pgvector extension & HNSW index definition exist
            ext_ver = (
                await session.execute(
                    text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
                )
            ).scalar()
            assert ext_ver == "0.8.2"

            idx_def = (
                await session.execute(
                    text(
                        "SELECT indexdef FROM pg_indexes "
                        "WHERE tablename = 'knowledge_embeddings' "
                        "AND indexname = 'ix_ke_embedding_hnsw_cosine'"
                    )
                )
            ).scalar()
            assert idx_def is not None
            assert "hnsw" in idx_def.lower()
            assert "vector_cosine_ops" in idx_def.lower()

            # Insert 2 chunks with orthogonal unit vectors and verify round-trip + cosine ordering
            org, _, kb, src, ver, c0 = await _seed_chunk_hierarchy(session)
            c1 = KnowledgeChunk(
                id=uuid.uuid4(),
                organization_id=org.id,
                knowledge_base_id=kb.id,
                source_id=src.id,
                source_version_id=ver.id,
                chunk_index=1,
                content="Second chunk",
                token_estimate=2,
                content_hash="b" * 64,
            )
            session.add(c1)
            await session.flush()

            v0 = _unit_vec(0)
            v1 = _unit_vec(1)
            await persist_chunk_embedding(
                session,
                organization_id=org.id,
                source_id=src.id,
                source_version_id=ver.id,
                chunk_id=c0.id,
                embedding_provider="gemini",
                embedding_model=RECOMMENDED_GEMINI_EMBEDDING_MODEL,
                vector=v0,
            )
            await persist_chunk_embedding(
                session,
                organization_id=org.id,
                source_id=src.id,
                source_version_id=ver.id,
                chunk_id=c1.id,
                embedding_provider="gemini",
                embedding_model=RECOMMENDED_GEMINI_EMBEDDING_MODEL,
                vector=v1,
            )
            await session.commit()

            # Retrieve & check float32 round-trip precision
            loaded = (
                await session.execute(
                    select(KnowledgeEmbedding).where(KnowledgeEmbedding.chunk_id == c0.id)
                )
            ).scalar_one()
            assert len(loaded.embedding) == RECOMMENDED_EMBEDDING_DIMENSION
            assert abs(loaded.embedding[0] - 1.0) < 1e-5
            assert abs(math.sqrt(sum(x * x for x in loaded.embedding)) - 1.0) < 1e-5

            # Real cosine distance query: query == v0 => c0 must rank strictly first
            q_lit = "[" + ",".join(str(x) for x in v0) + "]"
            ordered = (
                await session.execute(
                    text(
                        "SELECT chunk_id, embedding <=> CAST(:q AS vector(1536)) AS dist "
                        "FROM knowledge_embeddings "
                        "WHERE organization_id = :org "
                        "ORDER BY dist ASC"
                    ),
                    {"q": q_lit, "org": org.id},
                )
            ).fetchall()
            assert ordered[0][0] == c0.id
            assert float(ordered[0][1]) < 1e-5
            assert ordered[1][0] == c1.id
            assert float(ordered[1][1]) > 0.9

            # Wrong dimension rejected by PostgreSQL
            with pytest.raises((DBAPIError, IntegrityError)):
                await session.execute(
                    text(
                        "INSERT INTO knowledge_embeddings "
                        "(id, organization_id, source_id, source_version_id, chunk_id, "
                        " embedding_provider, embedding_model, embedding_dimension, normalization, embedding) "
                        "VALUES (:id, :org, :src, :ver, :chk, 'gemini', 'bad-dim', 1536, 'l2', '[1,2]'::vector)"
                    ),
                    {"id": uuid.uuid4(), "org": org.id, "src": src.id, "ver": ver.id, "chk": c0.id},
                )
            await session.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pgvector_concurrent_duplicate_persistence_and_model_separation() -> None:
    url = _guard_test_url()
    engine = create_async_engine(url)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as setup:
            org, _, _, src, ver, chunk = await _seed_chunk_hierarchy(setup)
            await setup.commit()

        async def write_once(vec_idx: int, model: str) -> uuid.UUID:
            async with maker() as s:
                row = await persist_chunk_embedding(
                    s,
                    organization_id=org.id,
                    source_id=src.id,
                    source_version_id=ver.id,
                    chunk_id=chunk.id,
                    embedding_provider="gemini",
                    embedding_model=model,
                    vector=_unit_vec(vec_idx),
                )
                await s.commit()
                return row.id

        # Two concurrent writers for identical config must converge on one row
        id_a, id_b = await asyncio.gather(
            write_once(0, RECOMMENDED_GEMINI_EMBEDDING_MODEL),
            write_once(2, RECOMMENDED_GEMINI_EMBEDDING_MODEL),
        )
        assert id_a == id_b

        # Separate model config coexists independently
        id_other = await write_once(3, "gemini-embedding-exp-03-07")
        assert id_other != id_a

        async with maker() as verify:
            rows = (
                await verify.execute(
                    select(KnowledgeEmbedding).where(KnowledgeEmbedding.chunk_id == chunk.id)
                )
            ).scalars().all()
            assert len(rows) == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pgvector_orm_vectortype_direct_insert_and_retrieve() -> None:
    """Exercises standard SQLAlchemy ORM add/commit/expire/select through VectorType."""
    url = _guard_test_url()
    engine = create_async_engine(url)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as session:
            org, _, _, src, ver, chunk = await _seed_chunk_hierarchy(session)
            raw = _unit_vec(7)
            emb = KnowledgeEmbedding(
                id=uuid.uuid4(),
                organization_id=org.id,
                source_id=src.id,
                source_version_id=ver.id,
                chunk_id=chunk.id,
                embedding_provider="gemini",
                embedding_model="gemini-embedding-orm-test",
                embedding_dimension=RECOMMENDED_EMBEDDING_DIMENSION,
                normalization="l2",
                embedding=tuple(raw),
            )
            session.add(emb)
            await session.commit()
            emb_id = emb.id

        async with maker() as reader:
            loaded = (
                await reader.execute(
                    select(KnowledgeEmbedding).where(KnowledgeEmbedding.id == emb_id)
                )
            ).scalar_one()
            assert isinstance(loaded.embedding, tuple)
            assert len(loaded.embedding) == RECOMMENDED_EMBEDDING_DIMENSION
            assert abs(loaded.embedding[7] - 1.0) < 1e-5
            assert abs(loaded.embedding[0]) < 1e-5
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pgvector_composite_fk_tenant_source_version_matrix() -> None:
    """Independently verifies valid insert succeeds and cross-org, cross-source, cross-version fail."""
    url = _guard_test_url()
    engine = create_async_engine(url)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as setup:
            org1, _, kb1, src1, ver1, chunk1 = await _seed_chunk_hierarchy(setup)
            org2 = Organization(id=uuid.uuid4(), name="Other Org")
            src2 = KnowledgeSource(
                id=uuid.uuid4(),
                organization_id=org1.id,
                knowledge_base_id=kb1.id,
                source_type=KnowledgeSourceType.manual_text,
                title="Second Source",
            )
            ver2 = KnowledgeSourceVersion(
                id=uuid.uuid4(),
                organization_id=org1.id,
                source_id=src1.id,
                knowledge_base_id=kb1.id,
                version_number=2,
            )
            setup.add_all([org2, src2, ver2])
            await setup.commit()

        q_lit = "[" + ",".join(str(x) for x in _unit_vec(0)) + "]"
        insert_sql = text(
            "INSERT INTO knowledge_embeddings "
            "(id, organization_id, source_id, source_version_id, chunk_id, "
            " embedding_provider, embedding_model, embedding_dimension, normalization, embedding) "
            "VALUES (:id, :org, :src, :ver, :chk, 'gemini', :model, 1536, 'l2', CAST(:vec AS vector(1536)))"
        )

        # Valid same-tenant / same-source / same-version accepted
        async with maker() as s_ok:
            await s_ok.execute(
                insert_sql,
                {
                    "id": uuid.uuid4(),
                    "org": org1.id,
                    "src": src1.id,
                    "ver": ver1.id,
                    "chk": chunk1.id,
                    "model": "valid-matrix-model",
                    "vec": q_lit,
                },
            )
            await s_ok.commit()

        # Cross-org, cross-source, cross-version all rejected by composite FK
        invalid_cases = [
            ("cross-org", org2.id, src1.id, ver1.id),
            ("cross-source", org1.id, src2.id, ver1.id),
            ("cross-version", org1.id, src1.id, ver2.id),
        ]
        for label, bad_org, bad_src, bad_ver in invalid_cases:
            async with maker() as s_bad:
                with pytest.raises(IntegrityError):
                    await s_bad.execute(
                        insert_sql,
                        {
                            "id": uuid.uuid4(),
                            "org": bad_org,
                            "src": bad_src,
                            "ver": bad_ver,
                            "chk": chunk1.id,
                            "model": f"bad-{label}",
                            "vec": q_lit,
                        },
                    )
                await s_bad.rollback()
    finally:
        await engine.dispose()
