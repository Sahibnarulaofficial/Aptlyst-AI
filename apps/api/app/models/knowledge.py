"""SQLAlchemy models for Knowledge Management (Stage G.3.4.1 foundation).

Implements tenant-safe relational tables for independent (`chatbot`) and
reusable (`shared`) knowledge bases, sources, immutable source versions,
source-level chatbot permissions, chunks, structured FAQ entries, durable
ingestion jobs, and append-only ingestion events.

Note: `knowledge_embeddings` is intentionally deferred until `pgvector` is
enabled and the final `gemini-embedding-001` output dimension is approved.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    cast,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import UserDefinedType

from app.db.base import Base
from app.services.embeddings.base import RECOMMENDED_EMBEDDING_DIMENSION


class VectorType(UserDefinedType):
    """Zero-dependency SQLAlchemy type mapping to pgvector `vector(dim)`."""

    cache_ok = True

    def __init__(self, dimensions: int = RECOMMENDED_EMBEDDING_DIMENSION) -> None:
        self.dimensions = dimensions

    def get_col_spec(self, **kw: Any) -> str:
        return f"vector({self.dimensions})"

    def bind_expression(self, bindvalue: Any) -> Any:
        # Ensure asyncpg binds the text vector literal explicitly as vector(dim)
        # rather than letting PostgreSQL infer an ambiguous `text` parameter type.
        return cast(bindvalue, self)

    def bind_processor(self, dialect: Any):  # type: ignore[no-untyped-def]
        def process(value: Any) -> str | None:
            if value is None:
                return None
            if isinstance(value, str):
                return value
            return "[" + ",".join(f"{float(v):.8g}" for v in value) + "]"

        return process

    def result_processor(self, dialect: Any, coltype: Any):  # type: ignore[no-untyped-def]
        def process(value: Any) -> tuple[float, ...] | None:
            if value is None:
                return None
            if isinstance(value, (list, tuple)):
                return tuple(float(v) for v in value)
            stripped = str(value).strip().strip("[]")
            if not stripped:
                return ()
            return tuple(float(part) for part in stripped.split(","))

        return process


class KnowledgeBaseScope(str, enum.Enum):
    chatbot = "chatbot"
    shared = "shared"


class KnowledgeBaseStatus(str, enum.Enum):
    active = "active"
    archived = "archived"


class KnowledgeSourceType(str, enum.Enum):
    website = "website"
    pdf = "pdf"
    manual_text = "manual_text"
    faq = "faq"


class KnowledgeSourceStatus(str, enum.Enum):
    pending = "pending"
    processing = "processing"
    ready = "ready"
    failed = "failed"
    disabled = "disabled"
    deleting = "deleting"


class KnowledgeAccessMode(str, enum.Enum):
    inherited_kb = "inherited_kb"
    explicit_chatbots = "explicit_chatbots"


class KnowledgeVersionStatus(str, enum.Enum):
    building = "building"
    active = "active"
    superseded = "superseded"
    failed = "failed"
    deleted = "deleted"


class KnowledgeJobType(str, enum.Enum):
    crawl = "crawl"
    parse_pdf = "parse_pdf"
    index_text = "index_text"
    index_faq = "index_faq"
    reindex = "reindex"
    delete_cleanup = "delete_cleanup"


class KnowledgeJobStatus(str, enum.Enum):
    queued = "queued"
    leased = "leased"
    running = "running"
    completed = "completed"
    failed = "failed"
    cancelled = "cancelled"


class KnowledgeBase(Base):
    __tablename__ = "knowledge_bases"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    scope: Mapped[KnowledgeBaseScope] = mapped_column(
        Enum(KnowledgeBaseScope, name="knowledge_base_scope"),
        nullable=False,
    )
    owner_chatbot_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    status: Mapped[KnowledgeBaseStatus] = mapped_column(
        Enum(KnowledgeBaseStatus, name="knowledge_base_status"),
        nullable=False,
        default=KnowledgeBaseStatus.active,
        server_default="active",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_kb_id_org_id"),
        UniqueConstraint("id", "organization_id", "scope", name="uq_kb_id_org_scope"),
        ForeignKeyConstraint(
            ["owner_chatbot_id", "organization_id"],
            ["chatbots.id", "chatbots.organization_id"],
            ondelete="CASCADE",
            name="fk_kb_owner_chatbot_org",
        ),
        CheckConstraint(
            "(scope = 'chatbot' AND owner_chatbot_id IS NOT NULL) OR "
            "(scope = 'shared' AND owner_chatbot_id IS NULL)",
            name="ck_kb_scope_owner_consistency",
        ),
        Index("ix_kb_org_scope_status", "organization_id", "scope", "status"),
    )


class ChatbotKnowledgeBase(Base):
    """Association between chatbots and *shared* knowledge bases only."""

    __tablename__ = "chatbot_knowledge_bases"

    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    chatbot_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    knowledge_base_scope: Mapped[KnowledgeBaseScope] = mapped_column(
        Enum(KnowledgeBaseScope, name="knowledge_base_scope"),
        nullable=False,
        default=KnowledgeBaseScope.shared,
        server_default="shared",
    )
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["chatbot_id", "organization_id"],
            ["chatbots.id", "chatbots.organization_id"],
            ondelete="CASCADE",
            name="fk_ckb_chatbot_org",
        ),
        ForeignKeyConstraint(
            ["knowledge_base_id", "organization_id", "knowledge_base_scope"],
            ["knowledge_bases.id", "knowledge_bases.organization_id", "knowledge_bases.scope"],
            ondelete="CASCADE",
            name="fk_ckb_shared_kb_org",
        ),
        CheckConstraint("knowledge_base_scope = 'shared'", name="ck_ckb_shared_scope_only"),
        Index("ix_ckb_org_kb", "organization_id", "knowledge_base_id"),
    )


class KnowledgeSource(Base):
    __tablename__ = "knowledge_sources"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_type: Mapped[KnowledgeSourceType] = mapped_column(
        Enum(KnowledgeSourceType, name="knowledge_source_type"),
        nullable=False,
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[KnowledgeSourceStatus] = mapped_column(
        Enum(KnowledgeSourceStatus, name="knowledge_source_status"),
        nullable=False,
        default=KnowledgeSourceStatus.pending,
        server_default="pending",
    )
    active_version_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    canonical_uri: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    storage_object_key: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    access_mode: Mapped[KnowledgeAccessMode] = mapped_column(
        Enum(KnowledgeAccessMode, name="knowledge_access_mode"),
        nullable=False,
        default=KnowledgeAccessMode.inherited_kb,
        server_default="inherited_kb",
    )
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message_safe: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_ks_id_org_id"),
        UniqueConstraint("id", "knowledge_base_id", "organization_id", name="uq_ks_id_kb_org"),
        ForeignKeyConstraint(
            ["knowledge_base_id", "organization_id"],
            ["knowledge_bases.id", "knowledge_bases.organization_id"],
            ondelete="CASCADE",
            name="fk_ks_kb_org",
        ),
        ForeignKeyConstraint(
            ["active_version_id", "id", "knowledge_base_id", "organization_id"],
            [
                "knowledge_source_versions.id",
                "knowledge_source_versions.source_id",
                "knowledge_source_versions.knowledge_base_id",
                "knowledge_source_versions.organization_id",
            ],
            use_alter=True,
            name="fk_ks_active_version_ownership",
        ),
        Index("ix_ks_org_kb_status", "organization_id", "knowledge_base_id", "status"),
        Index("ix_ks_org_type_status", "organization_id", "source_type", "status"),
    )


class KnowledgeSourcePermission(Base):
    """Explicit chatbot-level retrieval ACL for shared knowledge sources."""

    __tablename__ = "knowledge_source_permissions"

    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    chatbot_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    can_retrieve: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    granted_by_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    granted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["source_id", "organization_id"],
            ["knowledge_sources.id", "knowledge_sources.organization_id"],
            ondelete="CASCADE",
            name="fk_ksp_source_org",
        ),
        ForeignKeyConstraint(
            ["chatbot_id", "organization_id"],
            ["chatbots.id", "chatbots.organization_id"],
            ondelete="CASCADE",
            name="fk_ksp_chatbot_org",
        ),
        CheckConstraint(
            "NOT (can_retrieve = true AND revoked_at IS NOT NULL)",
            name="ck_ksp_revoked_cannot_retrieve",
        ),
        Index("ix_ksp_org_chatbot_retrieve", "organization_id", "chatbot_id", "can_retrieve"),
    )


class KnowledgeSourceVersion(Base):
    __tablename__ = "knowledge_source_versions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[KnowledgeVersionStatus] = mapped_column(
        Enum(KnowledgeVersionStatus, name="knowledge_version_status"),
        nullable=False,
        default=KnowledgeVersionStatus.building,
        server_default="building",
    )
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    char_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    embedding_provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    embedding_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    embedding_dimension: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("source_id", "version_number", name="uq_ksv_source_version_number"),
        UniqueConstraint(
            "id", "source_id", "knowledge_base_id", "organization_id", name="uq_ksv_id_source_kb_org"
        ),
        UniqueConstraint("id", "source_id", "organization_id", name="uq_ksv_id_source_org"),
        ForeignKeyConstraint(
            ["source_id", "knowledge_base_id", "organization_id"],
            [
                "knowledge_sources.id",
                "knowledge_sources.knowledge_base_id",
                "knowledge_sources.organization_id",
            ],
            ondelete="CASCADE",
            name="fk_ksv_source_kb_org",
        ),
        CheckConstraint("version_number >= 1", name="ck_ksv_version_positive"),
        CheckConstraint("char_count >= 0 AND chunk_count >= 0", name="ck_ksv_counts_non_negative"),
        CheckConstraint(
            "embedding_dimension IS NULL OR embedding_dimension > 0",
            name="ck_ksv_embedding_dim_positive",
        ),
        Index("ix_ksv_org_source_status", "organization_id", "source_id", "status"),
    )


class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    heading_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    page_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    token_estimate: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        UniqueConstraint("source_version_id", "chunk_index", name="uq_kc_version_chunk_index"),
        UniqueConstraint(
            "id",
            "source_version_id",
            "source_id",
            "organization_id",
            name="uq_kc_id_version_source_org",
        ),
        ForeignKeyConstraint(
            ["source_version_id", "source_id", "knowledge_base_id", "organization_id"],
            [
                "knowledge_source_versions.id",
                "knowledge_source_versions.source_id",
                "knowledge_source_versions.knowledge_base_id",
                "knowledge_source_versions.organization_id",
            ],
            ondelete="CASCADE",
            name="fk_kc_version_source_kb_org",
        ),
        CheckConstraint("chunk_index >= 0", name="ck_kc_chunk_index_non_negative"),
        CheckConstraint("token_estimate >= 0", name="ck_kc_token_estimate_non_negative"),
        CheckConstraint("page_number IS NULL OR page_number >= 1", name="ck_kc_page_positive"),
        Index("ix_kc_org_source_version", "organization_id", "source_id", "source_version_id"),
    )


class KnowledgeFaqEntry(Base):
    __tablename__ = "knowledge_faq_entries"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    answer: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_question_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("source_id", "normalized_question_hash", name="uq_kfe_source_question_hash"),
        ForeignKeyConstraint(
            ["source_id", "organization_id"],
            ["knowledge_sources.id", "knowledge_sources.organization_id"],
            ondelete="CASCADE",
            name="fk_kfe_source_org",
        ),
        CheckConstraint("length(btrim(question)) > 0", name="ck_kfe_question_non_empty"),
        CheckConstraint("length(btrim(answer)) > 0", name="ck_kfe_answer_non_empty"),
        Index("ix_kfe_org_source_active", "organization_id", "source_id", "is_active"),
    )


class KnowledgeIngestionJob(Base):
    __tablename__ = "knowledge_ingestion_jobs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    job_type: Mapped[KnowledgeJobType] = mapped_column(
        Enum(KnowledgeJobType, name="knowledge_job_type"),
        nullable=False,
    )
    status: Mapped[KnowledgeJobStatus] = mapped_column(
        Enum(KnowledgeJobStatus, name="knowledge_job_status"),
        nullable=False,
        default=KnowledgeJobStatus.queued,
        server_default="queued",
    )
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    lease_owner: Mapped[str | None] = mapped_column(String(255), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3, server_default="3")
    next_run_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    last_error_safe: Mapped[str | None] = mapped_column(Text, nullable=True)
    progress_current: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    progress_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_kij_id_org_id"),
        ForeignKeyConstraint(
            ["source_id", "organization_id"],
            ["knowledge_sources.id", "knowledge_sources.organization_id"],
            ondelete="CASCADE",
            name="fk_kij_source_org",
        ),
        ForeignKeyConstraint(
            ["source_version_id", "source_id", "organization_id"],
            [
                "knowledge_source_versions.id",
                "knowledge_source_versions.source_id",
                "knowledge_source_versions.organization_id",
            ],
            ondelete="RESTRICT",
            name="fk_kij_version_source_org",
        ),
        CheckConstraint("attempt_count >= 0", name="ck_kij_attempt_non_negative"),
        CheckConstraint("max_attempts >= 1", name="ck_kij_max_attempts_positive"),
        CheckConstraint(
            "progress_current >= 0 AND (progress_total IS NULL OR progress_total >= 0)",
            name="ck_kij_progress_non_negative",
        ),
        Index("ix_kij_claim_queue", "status", "next_run_at", "lease_expires_at"),
        Index("ix_kij_org_source", "organization_id", "source_id", "created_at"),
    )


class KnowledgeIngestionEvent(Base):
    """Append-only event history for ingestion jobs (no secrets or raw contents)."""

    __tablename__ = "knowledge_ingestion_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    job_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details_safe: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["job_id", "organization_id"],
            ["knowledge_ingestion_jobs.id", "knowledge_ingestion_jobs.organization_id"],
            ondelete="CASCADE",
            name="fk_kie_job_org",
        ),
        Index("ix_kie_org_job_created", "organization_id", "job_id", "created_at"),
    )


class KnowledgeEmbedding(Base):
    """pgvector-backed embedding storage bound strictly to chunk/version/source/org ownership."""

    __tablename__ = "knowledge_embeddings"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    chunk_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    embedding_provider: Mapped[str] = mapped_column(String(64), nullable=False)
    embedding_model: Mapped[str] = mapped_column(String(128), nullable=False)
    embedding_dimension: Mapped[int] = mapped_column(Integer, nullable=False)
    normalization: Mapped[str] = mapped_column(
        String(32), nullable=False, default="l2", server_default="l2"
    )
    embedding: Mapped[tuple[float, ...]] = mapped_column(
        VectorType(RECOMMENDED_EMBEDDING_DIMENSION), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "chunk_id",
            "embedding_provider",
            "embedding_model",
            "embedding_dimension",
            name="uq_ke_chunk_provider_model_dim",
        ),
        ForeignKeyConstraint(
            ["chunk_id", "source_version_id", "source_id", "organization_id"],
            [
                "knowledge_chunks.id",
                "knowledge_chunks.source_version_id",
                "knowledge_chunks.source_id",
                "knowledge_chunks.organization_id",
            ],
            ondelete="CASCADE",
            name="fk_ke_chunk_version_source_org",
        ),
        CheckConstraint(
            f"embedding_dimension = {RECOMMENDED_EMBEDDING_DIMENSION}",
            name="ck_ke_dimension_matches_column",
        ),
        CheckConstraint("length(btrim(embedding_provider)) > 0", name="ck_ke_provider_non_empty"),
        CheckConstraint("length(btrim(embedding_model)) > 0", name="ck_ke_model_non_empty"),
        Index("ix_ke_org_model_version", "organization_id", "embedding_model", "source_version_id"),
    )
