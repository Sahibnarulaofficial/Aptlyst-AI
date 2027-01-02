"""Schema & security foundation tests for Knowledge Management (Stage G.3.4.1)."""

from __future__ import annotations

import uuid
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, UniqueConstraint

from app.db.base import Base
import app.models  # noqa: F401
from app.models.knowledge import (
    ChatbotKnowledgeBase,
    KnowledgeBase,
    KnowledgeChunk,
    KnowledgeFaqEntry,
    KnowledgeIngestionEvent,
    KnowledgeIngestionJob,
    KnowledgeSource,
    KnowledgeSourcePermission,
    KnowledgeSourceVersion,
)
from app.services.knowledge_storage import (
    ALLOWED_PDF_CONTENT_TYPES,
    INITIAL_EMBEDDING_MODEL,
    INITIAL_EMBEDDING_PROVIDER,
    KNOWLEDGE_STORAGE_BUCKET,
    KNOWLEDGE_STORAGE_PUBLIC,
    MAX_CRAWL_DEPTH,
    MAX_CRAWL_PAGES,
    MAX_FAQ_ENTRIES_PER_SOURCE,
    MAX_MANUAL_TEXT_CHARS,
    MAX_PDF_BYTES,
    MAX_PDF_PAGES,
    build_pdf_object_key,
)


def _constraint_names(model: type) -> set[str]:
    return {c.name for c in model.__table__.constraints if c.name}


def _check_sql(model: type, name: str) -> str:
    for c in model.__table__.constraints:
        if isinstance(c, CheckConstraint) and c.name == name:
            return str(c.sqltext)
    raise AssertionError(f"Missing CheckConstraint {name} on {model.__tablename__}")


def test_all_nine_foundation_tables_registered_and_embeddings_deferred() -> None:
    expected = {
        "knowledge_bases",
        "chatbot_knowledge_bases",
        "knowledge_sources",
        "knowledge_source_permissions",
        "knowledge_source_versions",
        "knowledge_chunks",
        "knowledge_faq_entries",
        "knowledge_ingestion_jobs",
        "knowledge_ingestion_events",
    }
    assert expected.issubset(set(Base.metadata.tables.keys()))
    # Stage G.3.4.3.1 added the KnowledgeEmbedding model (local migration only).
    assert "knowledge_embeddings" in Base.metadata.tables


def test_composite_tenant_safe_foreign_keys_and_uniques() -> None:
    assert "uq_kb_id_org_id" in _constraint_names(KnowledgeBase)
    assert "uq_kb_id_org_scope" in _constraint_names(KnowledgeBase)
    assert "fk_kb_owner_chatbot_org" in _constraint_names(KnowledgeBase)

    assert "fk_ckb_chatbot_org" in _constraint_names(ChatbotKnowledgeBase)
    assert "fk_ckb_shared_kb_org" in _constraint_names(ChatbotKnowledgeBase)

    assert "uq_ks_id_org_id" in _constraint_names(KnowledgeSource)
    assert "uq_ks_id_kb_org" in _constraint_names(KnowledgeSource)
    assert "fk_ks_kb_org" in _constraint_names(KnowledgeSource)
    assert "fk_ks_active_version_ownership" in _constraint_names(KnowledgeSource)

    assert "fk_ksp_source_org" in _constraint_names(KnowledgeSourcePermission)
    assert "fk_ksp_chatbot_org" in _constraint_names(KnowledgeSourcePermission)

    assert "uq_ksv_source_version_number" in _constraint_names(KnowledgeSourceVersion)
    assert "uq_ksv_id_source_kb_org" in _constraint_names(KnowledgeSourceVersion)
    assert "fk_ksv_source_kb_org" in _constraint_names(KnowledgeSourceVersion)

    assert "uq_kc_version_chunk_index" in _constraint_names(KnowledgeChunk)
    assert "fk_kc_version_source_kb_org" in _constraint_names(KnowledgeChunk)

    assert "uq_kfe_source_question_hash" in _constraint_names(KnowledgeFaqEntry)
    assert "fk_kfe_source_org" in _constraint_names(KnowledgeFaqEntry)

    assert "uq_kij_id_org_id" in _constraint_names(KnowledgeIngestionJob)
    assert "fk_kij_source_org" in _constraint_names(KnowledgeIngestionJob)
    assert "fk_kij_version_source_org" in _constraint_names(KnowledgeIngestionJob)

    assert "fk_kie_job_org" in _constraint_names(KnowledgeIngestionEvent)


def test_active_version_fk_binds_source_kb_and_organization() -> None:
    fks = [
        c
        for c in KnowledgeSource.__table__.constraints
        if isinstance(c, ForeignKeyConstraint) and c.name == "fk_ks_active_version_ownership"
    ]
    assert len(fks) == 1
    fk = fks[0]
    assert [col.name for col in fk.columns] == [
        "active_version_id",
        "id",
        "knowledge_base_id",
        "organization_id",
    ]
    assert [el.target_fullname for el in fk.elements] == [
        "knowledge_source_versions.id",
        "knowledge_source_versions.source_id",
        "knowledge_source_versions.knowledge_base_id",
        "knowledge_source_versions.organization_id",
    ]


def test_check_constraints_enforce_scope_revocation_and_non_negative_invariants() -> None:
    assert "scope = 'chatbot' AND owner_chatbot_id IS NOT NULL" in _check_sql(
        KnowledgeBase, "ck_kb_scope_owner_consistency"
    )
    assert "knowledge_base_scope = 'shared'" in _check_sql(
        ChatbotKnowledgeBase, "ck_ckb_shared_scope_only"
    )
    assert "can_retrieve = true AND revoked_at IS NOT NULL" in _check_sql(
        KnowledgeSourcePermission, "ck_ksp_revoked_cannot_retrieve"
    )
    assert "version_number >= 1" in _check_sql(KnowledgeSourceVersion, "ck_ksv_version_positive")
    assert "attempt_count >= 0" in _check_sql(KnowledgeIngestionJob, "ck_kij_attempt_non_negative")
    assert "max_attempts >= 1" in _check_sql(KnowledgeIngestionJob, "ck_kij_max_attempts_positive")


def test_job_idempotency_key_is_unique() -> None:
    unique_cols = {
        tuple(c.name for c in u.columns)
        for u in KnowledgeIngestionJob.__table__.constraints
        if isinstance(u, UniqueConstraint)
    }
    assert ("idempotency_key",) in unique_cols


def test_storage_config_and_global_limits_match_approved_baseline() -> None:
    assert KNOWLEDGE_STORAGE_BUCKET == "knowledge-documents"
    assert KNOWLEDGE_STORAGE_PUBLIC is False
    assert ALLOWED_PDF_CONTENT_TYPES == frozenset({"application/pdf"})
    assert MAX_PDF_BYTES == 10 * 1024 * 1024
    assert MAX_PDF_PAGES == 100
    assert MAX_CRAWL_PAGES == 25
    assert MAX_CRAWL_DEPTH == 2
    assert MAX_MANUAL_TEXT_CHARS == 100_000
    assert MAX_FAQ_ENTRIES_PER_SOURCE == 500
    assert INITIAL_EMBEDDING_PROVIDER == "gemini"
    assert INITIAL_EMBEDDING_MODEL == "gemini-embedding-001"

    org_id, src_id, ver_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    assert build_pdf_object_key(org_id, src_id, ver_id) == f"{org_id}/{src_id}/{ver_id}.pdf"


def test_job_version_fk_uses_restrict_and_non_nullable_columns() -> None:
    cols = KnowledgeIngestionJob.__table__.c
    assert cols["source_version_id"].nullable is False
    assert cols["source_id"].nullable is False
    assert cols["organization_id"].nullable is False

    fks = [
        c
        for c in KnowledgeIngestionJob.__table__.constraints
        if isinstance(c, ForeignKeyConstraint) and c.name == "fk_kij_version_source_org"
    ]
    assert len(fks) == 1
    assert fks[0].ondelete == "RESTRICT"


def test_migration_defines_restrict_fk_and_append_only_update_trigger_only() -> None:
    from pathlib import Path

    migration_path = (
        Path(__file__).resolve().parent.parent
        / "alembic"
        / "versions"
        / "20270102_1700_f9a0b1c2d3e4_add_knowledge_management_foundation.py"
    )
    src = migration_path.read_text(encoding="utf-8")

    # RESTRICT FK (no composite SET NULL)
    assert 'ondelete="RESTRICT"' in src
    assert 'ondelete="SET NULL"' not in src
    assert 'sa.Column("source_version_id", postgresql.UUID(as_uuid=True), nullable=False)' in src

    # Append-only BEFORE UPDATE trigger created on upgrade and dropped on downgrade
    assert "CREATE OR REPLACE FUNCTION prevent_knowledge_ingestion_event_update()" in src
    assert "BEFORE UPDATE ON knowledge_ingestion_events" in src
    assert "append-only" in src
    assert "DROP TRIGGER IF EXISTS trg_kie_append_only_no_update ON knowledge_ingestion_events" in src
    assert "DROP FUNCTION IF EXISTS prevent_knowledge_ingestion_event_update()" in src
    # Must NOT block DELETE unconditionally (preserves parent ON DELETE CASCADE)
    assert "BEFORE DELETE ON knowledge_ingestion_events" not in src
    assert "BEFORE UPDATE OR DELETE ON knowledge_ingestion_events" not in src

