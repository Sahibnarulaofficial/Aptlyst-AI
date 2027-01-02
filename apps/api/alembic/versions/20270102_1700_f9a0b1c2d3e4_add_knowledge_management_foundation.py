"""Add Knowledge Management schema and security foundation (Stage G.3.4.1).

Revision ID: f9a0b1c2d3e4
Revises: e8f9a0b1c2d3
Create Date: 2027-01-02 17:00:00.000000

Note:
- Does NOT enable `pgvector` or `pg_trgm` (requires separate operational approval).
- Does NOT create `knowledge_embeddings` (deferred until `pgvector` is enabled and
  the final `gemini-embedding-001` output dimension is approved).
- Enables RLS and revokes `anon`/`authenticated` privileges on every new table
  so PostgREST/public roles fail closed. Backend session `SET LOCAL app.current_org_id`
  policies are deferred until the session layer sets transaction-scoped org context.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f9a0b1c2d3e4"
down_revision = "e8f9a0b1c2d3"
branch_labels = None
depends_on = None

KNOWLEDGE_TABLES = (
    "knowledge_bases",
    "chatbot_knowledge_bases",
    "knowledge_sources",
    "knowledge_source_permissions",
    "knowledge_source_versions",
    "knowledge_chunks",
    "knowledge_faq_entries",
    "knowledge_ingestion_jobs",
    "knowledge_ingestion_events",
)

ENUM_SPECS = (
    ("knowledge_base_scope", ("chatbot", "shared")),
    ("knowledge_base_status", ("active", "archived")),
    ("knowledge_source_type", ("website", "pdf", "manual_text", "faq")),
    (
        "knowledge_source_status",
        ("pending", "processing", "ready", "failed", "disabled", "deleting"),
    ),
    ("knowledge_access_mode", ("inherited_kb", "explicit_chatbots")),
    ("knowledge_version_status", ("building", "active", "superseded", "failed", "deleted")),
    (
        "knowledge_job_type",
        ("crawl", "parse_pdf", "index_text", "index_faq", "reindex", "delete_cleanup"),
    ),
    (
        "knowledge_job_status",
        ("queued", "leased", "running", "completed", "failed", "cancelled"),
    ),
)


def upgrade() -> None:
    bind = op.get_bind()
    for enum_name, values in ENUM_SPECS:
        postgresql.ENUM(*values, name=enum_name).create(bind, checkfirst=True)

    kb_scope_enum = postgresql.ENUM("chatbot", "shared", name="knowledge_base_scope", create_type=False)
    kb_status_enum = postgresql.ENUM("active", "archived", name="knowledge_base_status", create_type=False)
    source_type_enum = postgresql.ENUM("website", "pdf", "manual_text", "faq", name="knowledge_source_type", create_type=False)
    source_status_enum = postgresql.ENUM(
        "pending", "processing", "ready", "failed", "disabled", "deleting",
        name="knowledge_source_status", create_type=False,
    )
    access_mode_enum = postgresql.ENUM("inherited_kb", "explicit_chatbots", name="knowledge_access_mode", create_type=False)
    version_status_enum = postgresql.ENUM(
        "building", "active", "superseded", "failed", "deleted",
        name="knowledge_version_status", create_type=False,
    )
    job_type_enum = postgresql.ENUM(
        "crawl", "parse_pdf", "index_text", "index_faq", "reindex", "delete_cleanup",
        name="knowledge_job_type", create_type=False,
    )
    job_status_enum = postgresql.ENUM(
        "queued", "leased", "running", "completed", "failed", "cancelled",
        name="knowledge_job_status", create_type=False,
    )

    op.create_table(
        "knowledge_bases",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("scope", kb_scope_enum, nullable=False),
        sa.Column("owner_chatbot_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("status", kb_status_enum, nullable=False, server_default="active"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("id", "organization_id", name="uq_kb_id_org_id"),
        sa.UniqueConstraint("id", "organization_id", "scope", name="uq_kb_id_org_scope"),
        sa.ForeignKeyConstraint(
            ["owner_chatbot_id", "organization_id"],
            ["chatbots.id", "chatbots.organization_id"],
            ondelete="CASCADE",
            name="fk_kb_owner_chatbot_org",
        ),
        sa.CheckConstraint(
            "(scope = 'chatbot' AND owner_chatbot_id IS NOT NULL) OR "
            "(scope = 'shared' AND owner_chatbot_id IS NULL)",
            name="ck_kb_scope_owner_consistency",
        ),
    )
    op.create_index("ix_knowledge_bases_organization_id", "knowledge_bases", ["organization_id"])
    op.create_index("ix_kb_org_scope_status", "knowledge_bases", ["organization_id", "scope", "status"])

    op.create_table(
        "chatbot_knowledge_bases",
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("chatbot_id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("knowledge_base_id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("knowledge_base_scope", kb_scope_enum, nullable=False, server_default="shared"),
        sa.Column("created_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["chatbot_id", "organization_id"],
            ["chatbots.id", "chatbots.organization_id"],
            ondelete="CASCADE",
            name="fk_ckb_chatbot_org",
        ),
        sa.ForeignKeyConstraint(
            ["knowledge_base_id", "organization_id", "knowledge_base_scope"],
            ["knowledge_bases.id", "knowledge_bases.organization_id", "knowledge_bases.scope"],
            ondelete="CASCADE",
            name="fk_ckb_shared_kb_org",
        ),
        sa.CheckConstraint("knowledge_base_scope = 'shared'", name="ck_ckb_shared_scope_only"),
    )
    op.create_index("ix_ckb_org_kb", "chatbot_knowledge_bases", ["organization_id", "knowledge_base_id"])

    op.create_table(
        "knowledge_sources",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("knowledge_base_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_type", source_type_enum, nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("status", source_status_enum, nullable=False, server_default="pending"),
        sa.Column("active_version_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("canonical_uri", sa.String(length=2048), nullable=True),
        sa.Column("storage_object_key", sa.String(length=1024), nullable=True),
        sa.Column("content_hash", sa.String(length=64), nullable=True),
        sa.Column("access_mode", access_mode_enum, nullable=False, server_default="inherited_kb"),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message_safe", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("id", "organization_id", name="uq_ks_id_org_id"),
        sa.UniqueConstraint("id", "knowledge_base_id", "organization_id", name="uq_ks_id_kb_org"),
        sa.ForeignKeyConstraint(
            ["knowledge_base_id", "organization_id"],
            ["knowledge_bases.id", "knowledge_bases.organization_id"],
            ondelete="CASCADE",
            name="fk_ks_kb_org",
        ),
    )
    op.create_index("ix_ks_org_kb_status", "knowledge_sources", ["organization_id", "knowledge_base_id", "status"])
    op.create_index("ix_ks_org_type_status", "knowledge_sources", ["organization_id", "source_type", "status"])

    op.create_table(
        "knowledge_source_permissions",
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("source_id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("chatbot_id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("can_retrieve", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("granted_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("granted_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["source_id", "organization_id"],
            ["knowledge_sources.id", "knowledge_sources.organization_id"],
            ondelete="CASCADE",
            name="fk_ksp_source_org",
        ),
        sa.ForeignKeyConstraint(
            ["chatbot_id", "organization_id"],
            ["chatbots.id", "chatbots.organization_id"],
            ondelete="CASCADE",
            name="fk_ksp_chatbot_org",
        ),
        sa.CheckConstraint(
            "NOT (can_retrieve = true AND revoked_at IS NOT NULL)",
            name="ck_ksp_revoked_cannot_retrieve",
        ),
    )
    op.create_index(
        "ix_ksp_org_chatbot_retrieve",
        "knowledge_source_permissions",
        ["organization_id", "chatbot_id", "can_retrieve"],
    )

    op.create_table(
        "knowledge_source_versions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("knowledge_base_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("status", version_status_enum, nullable=False, server_default="building"),
        sa.Column("content_hash", sa.String(length=64), nullable=True),
        sa.Column("char_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("chunk_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("embedding_provider", sa.String(length=64), nullable=True),
        sa.Column("embedding_model", sa.String(length=128), nullable=True),
        sa.Column("embedding_dimension", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("source_id", "version_number", name="uq_ksv_source_version_number"),
        sa.UniqueConstraint(
            "id", "source_id", "knowledge_base_id", "organization_id", name="uq_ksv_id_source_kb_org"
        ),
        sa.UniqueConstraint("id", "source_id", "organization_id", name="uq_ksv_id_source_org"),
        sa.ForeignKeyConstraint(
            ["source_id", "knowledge_base_id", "organization_id"],
            [
                "knowledge_sources.id",
                "knowledge_sources.knowledge_base_id",
                "knowledge_sources.organization_id",
            ],
            ondelete="CASCADE",
            name="fk_ksv_source_kb_org",
        ),
        sa.CheckConstraint("version_number >= 1", name="ck_ksv_version_positive"),
        sa.CheckConstraint("char_count >= 0 AND chunk_count >= 0", name="ck_ksv_counts_non_negative"),
        sa.CheckConstraint(
            "embedding_dimension IS NULL OR embedding_dimension > 0",
            name="ck_ksv_embedding_dim_positive",
        ),
    )
    op.create_index("ix_ksv_org_source_status", "knowledge_source_versions", ["organization_id", "source_id", "status"])

    # Enforce active_version_id belongs to the exact same (source_id, knowledge_base_id, organization_id).
    op.create_foreign_key(
        "fk_ks_active_version_ownership",
        "knowledge_sources",
        "knowledge_source_versions",
        ["active_version_id", "id", "knowledge_base_id", "organization_id"],
        ["id", "source_id", "knowledge_base_id", "organization_id"],
    )

    op.create_table(
        "knowledge_chunks",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("knowledge_base_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("heading_path", sa.Text(), nullable=True),
        sa.Column("page_number", sa.Integer(), nullable=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("token_estimate", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("metadata_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.UniqueConstraint("source_version_id", "chunk_index", name="uq_kc_version_chunk_index"),
        sa.ForeignKeyConstraint(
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
        sa.CheckConstraint("chunk_index >= 0", name="ck_kc_chunk_index_non_negative"),
        sa.CheckConstraint("token_estimate >= 0", name="ck_kc_token_estimate_non_negative"),
        sa.CheckConstraint("page_number IS NULL OR page_number >= 1", name="ck_kc_page_positive"),
    )
    op.create_index("ix_kc_org_source_version", "knowledge_chunks", ["organization_id", "source_id", "source_version_id"])

    op.create_table(
        "knowledge_faq_entries",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("answer", sa.Text(), nullable=False),
        sa.Column("normalized_question_hash", sa.String(length=64), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("source_id", "normalized_question_hash", name="uq_kfe_source_question_hash"),
        sa.ForeignKeyConstraint(
            ["source_id", "organization_id"],
            ["knowledge_sources.id", "knowledge_sources.organization_id"],
            ondelete="CASCADE",
            name="fk_kfe_source_org",
        ),
        sa.CheckConstraint("length(btrim(question)) > 0", name="ck_kfe_question_non_empty"),
        sa.CheckConstraint("length(btrim(answer)) > 0", name="ck_kfe_answer_non_empty"),
    )
    op.create_index("ix_kfe_org_source_active", "knowledge_faq_entries", ["organization_id", "source_id", "is_active"])

    op.create_table(
        "knowledge_ingestion_jobs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("job_type", job_type_enum, nullable=False),
        sa.Column("status", job_status_enum, nullable=False, server_default="queued"),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False, unique=True),
        sa.Column("lease_owner", sa.String(length=255), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("next_run_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("last_error_safe", sa.Text(), nullable=True),
        sa.Column("progress_current", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("progress_total", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("id", "organization_id", name="uq_kij_id_org_id"),
        sa.ForeignKeyConstraint(
            ["source_id", "organization_id"],
            ["knowledge_sources.id", "knowledge_sources.organization_id"],
            ondelete="CASCADE",
            name="fk_kij_source_org",
        ),
        sa.ForeignKeyConstraint(
            ["source_version_id", "source_id", "organization_id"],
            [
                "knowledge_source_versions.id",
                "knowledge_source_versions.source_id",
                "knowledge_source_versions.organization_id",
            ],
            ondelete="RESTRICT",
            name="fk_kij_version_source_org",
        ),
        sa.CheckConstraint("attempt_count >= 0", name="ck_kij_attempt_non_negative"),
        sa.CheckConstraint("max_attempts >= 1", name="ck_kij_max_attempts_positive"),
        sa.CheckConstraint(
            "progress_current >= 0 AND (progress_total IS NULL OR progress_total >= 0)",
            name="ck_kij_progress_non_negative",
        ),
    )
    op.create_index("ix_kij_claim_queue", "knowledge_ingestion_jobs", ["status", "next_run_at", "lease_expires_at"])
    op.create_index("ix_kij_org_source", "knowledge_ingestion_jobs", ["organization_id", "source_id", "created_at"])

    op.create_table(
        "knowledge_ingestion_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("details_safe", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["job_id", "organization_id"],
            ["knowledge_ingestion_jobs.id", "knowledge_ingestion_jobs.organization_id"],
            ondelete="CASCADE",
            name="fk_kie_job_org",
        ),
    )
    op.create_index(
        "ix_kie_org_job_created",
        "knowledge_ingestion_events",
        ["organization_id", "job_id", "created_at"],
    )

    # Append-only guard: reject UPDATE on knowledge_ingestion_events while preserving
    # parent-record ON DELETE CASCADE cleanup.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION prevent_knowledge_ingestion_event_update()
        RETURNS TRIGGER AS $$
        BEGIN
            RAISE EXCEPTION 'knowledge_ingestion_events is append-only; UPDATE is prohibited';
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_kie_append_only_no_update
        BEFORE UPDATE ON knowledge_ingestion_events
        FOR EACH ROW
        EXECUTE FUNCTION prevent_knowledge_ingestion_event_update()
        """
    )

    # Fail-closed RLS baseline matching existing backend-only Supabase security posture.
    for table_name in KNOWLEDGE_TABLES:
        op.execute(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY")
        op.execute(f"REVOKE ALL ON {table_name} FROM anon, authenticated")


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_kie_append_only_no_update ON knowledge_ingestion_events")
    op.execute("DROP FUNCTION IF EXISTS prevent_knowledge_ingestion_event_update()")
    op.drop_table("knowledge_ingestion_events")
    op.drop_table("knowledge_ingestion_jobs")
    op.drop_table("knowledge_faq_entries")
    op.drop_table("knowledge_chunks")
    op.drop_constraint("fk_ks_active_version_ownership", "knowledge_sources", type_="foreignkey")
    op.drop_table("knowledge_source_versions")
    op.drop_table("knowledge_source_permissions")
    op.drop_table("knowledge_sources")
    op.drop_table("chatbot_knowledge_bases")
    op.drop_table("knowledge_bases")

    bind = op.get_bind()
    for enum_name, _ in reversed(ENUM_SPECS):
        postgresql.ENUM(name=enum_name).drop(bind, checkfirst=True)
