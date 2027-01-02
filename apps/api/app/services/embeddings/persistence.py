"""Focused persistence service for validated Knowledge Management embeddings (G.3.4.3.1.2).

Uses PostgreSQL `INSERT ... ON CONFLICT DO NOTHING` + deterministic re-select so
concurrent writes for the same `(chunk_id, embedding_provider, embedding_model, embedding_dimension)`
never duplicate rows or crash with `IntegrityError`.

Does NOT perform live embedding calls or similarity-search retrieval.
All provider calls must occur outside database transactions before calling these helpers.
"""

from __future__ import annotations

from collections.abc import Sequence
import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.knowledge import KnowledgeChunk, KnowledgeEmbedding
from app.services.embeddings.base import (
    EmbeddingError,
    EmbeddingErrorCategory,
    RECOMMENDED_EMBEDDING_DIMENSION,
    normalize_l2,
)


class EmbeddingTenantMismatchError(PermissionError):
    """Raised when chunk ownership does not match the caller's organization/source/version."""


async def get_chunk_embedding(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    chunk_id: uuid.UUID,
    embedding_provider: str,
    embedding_model: str,
    embedding_dimension: int = RECOMMENDED_EMBEDDING_DIMENSION,
) -> KnowledgeEmbedding | None:
    """Fetch a tenant-scoped embedding for the exact chunk and model configuration."""
    result = await session.execute(
        select(KnowledgeEmbedding).where(
            KnowledgeEmbedding.organization_id == organization_id,
            KnowledgeEmbedding.chunk_id == chunk_id,
            KnowledgeEmbedding.embedding_provider == embedding_provider,
            KnowledgeEmbedding.embedding_model == embedding_model,
            KnowledgeEmbedding.embedding_dimension == embedding_dimension,
        )
    )
    return result.scalar_one_or_none()


async def has_compatible_embedding(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    chunk_id: uuid.UUID,
    embedding_provider: str,
    embedding_model: str,
    embedding_dimension: int = RECOMMENDED_EMBEDDING_DIMENSION,
) -> bool:
    existing = await get_chunk_embedding(
        session,
        organization_id=organization_id,
        chunk_id=chunk_id,
        embedding_provider=embedding_provider,
        embedding_model=embedding_model,
        embedding_dimension=embedding_dimension,
    )
    return existing is not None


async def persist_chunk_embedding(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    source_id: uuid.UUID,
    source_version_id: uuid.UUID,
    chunk_id: uuid.UUID,
    embedding_provider: str,
    embedding_model: str,
    vector: Sequence[float],
    embedding_dimension: int = RECOMMENDED_EMBEDDING_DIMENSION,
    normalization: str = "l2",
) -> KnowledgeEmbedding:
    """Validate and atomically/idempotently persist a single chunk embedding.

    - Verifies chunk exists and belongs to the exact `(organization_id, source_id, source_version_id)`.
    - Rejects incompatible dimensions, non-finite values, and zero-norm vectors.
    - Uses `INSERT ... ON CONFLICT DO NOTHING` on `uq_ke_chunk_provider_model_dim`
      so concurrent writers safely converge on the existing compatible row.
    - Never overwrites embeddings belonging to a different model or dimension.
    """
    clean_provider = (embedding_provider or "").strip()
    clean_model = (embedding_model or "").strip()
    if not clean_provider or not clean_model:
        raise EmbeddingError(
            "embedding_provider and embedding_model must be non-empty.",
            category=EmbeddingErrorCategory.CONFIGURATION,
            retryable=False,
        )
    if embedding_dimension != RECOMMENDED_EMBEDDING_DIMENSION:
        raise EmbeddingError(
            f"Unsupported embedding dimension {embedding_dimension}; expected {RECOMMENDED_EMBEDDING_DIMENSION}.",
            category=EmbeddingErrorCategory.CONFIGURATION,
            retryable=False,
        )
    if len(vector) != embedding_dimension:
        raise EmbeddingError(
            f"Vector length {len(vector)} does not match expected dimension {embedding_dimension}.",
            category=EmbeddingErrorCategory.MALFORMED_RESPONSE,
            retryable=False,
        )

    normalized = normalize_l2(vector) if normalization == "l2" else tuple(float(v) for v in vector)
    if normalization != "l2":
        normalize_l2(normalized)  # Validate finite & non-zero even if caller overrides label.

    chunk_res = await session.execute(
        select(KnowledgeChunk).where(KnowledgeChunk.id == chunk_id)
    )
    chunk = chunk_res.scalar_one_or_none()
    if (
        chunk is None
        or chunk.organization_id != organization_id
        or chunk.source_id != source_id
        or chunk.source_version_id != source_version_id
    ):
        raise EmbeddingTenantMismatchError(
            "Chunk does not exist or does not belong to the specified organization, source, and version."
        )

    stmt = (
        pg_insert(KnowledgeEmbedding)
        .values(
            id=uuid.uuid4(),
            organization_id=organization_id,
            source_id=source_id,
            source_version_id=source_version_id,
            chunk_id=chunk_id,
            embedding_provider=clean_provider,
            embedding_model=clean_model,
            embedding_dimension=embedding_dimension,
            normalization=normalization,
            embedding=normalized,
        )
        .on_conflict_do_nothing(
            index_elements=[
                "chunk_id",
                "embedding_provider",
                "embedding_model",
                "embedding_dimension",
            ]
        )
        .returning(KnowledgeEmbedding)
    )
    insert_res = await session.execute(stmt)
    inserted = insert_res.scalar_one_or_none()
    if inserted is not None:
        return inserted

    # Conflict lost the race: return the existing compatible row without overwriting it.
    existing = await get_chunk_embedding(
        session,
        organization_id=organization_id,
        chunk_id=chunk_id,
        embedding_provider=clean_provider,
        embedding_model=clean_model,
        embedding_dimension=embedding_dimension,
    )
    if existing is None:
        raise RuntimeError(
            "Concurrent embedding conflict occurred but existing row could not be loaded."
        )
    return existing
