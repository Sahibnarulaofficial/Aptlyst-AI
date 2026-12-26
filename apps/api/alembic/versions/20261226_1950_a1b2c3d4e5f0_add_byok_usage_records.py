"""Add append-only byok_usage_records table (Stage F.5.5.4E).

Revision ID: a1b2c3d4e5f0
Revises: f5a6b7c8d9e4
Create Date: 2026-12-26 19:50:00.000000+00:00

Additive only — zero edits to existing tables, credit-ledger RPCs, or pricing:
- Creates append-only `public.byok_usage_records` for durable BYOK usage and
  `customer_billed_unknown` attribution.
- Composite FK binds `(conversation_id, organization_id, chatbot_id)` to
  `public.conversations`.
- `UNIQUE (organization_id, request_correlation_id)` guarantees idempotent replay.
- RLS enabled with zero permissive policies (default-deny).
- Revokes all privileges from PUBLIC, anon, authenticated, service_role,
  aptlyst_app, and aptlyst_billing.
- UPDATE and DELETE blocked by `billing_ledger.prevent_append_only_mutation()`.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "a1b2c3d4e5f0"
down_revision: Union[str, None] = "f5a6b7c8d9e4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE_NAME = "byok_usage_records"


def _revoke_table_from_known_roles(table_name: str) -> None:
    op.execute(f"REVOKE ALL ON TABLE public.{table_name} FROM PUBLIC")
    op.execute(
        f"""
        DO $$
        DECLARE
            r text;
        BEGIN
            FOREACH r IN ARRAY ARRAY[
                'anon', 'authenticated', 'service_role',
                'aptlyst_app', 'aptlyst_billing'
            ] LOOP
                IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = r) THEN
                    EXECUTE format('REVOKE ALL ON TABLE public.{table_name} FROM %I', r);
                END IF;
            END LOOP;
        END;
        $$;
        """
    )


def upgrade() -> None:
    op.create_table(
        _TABLE_NAME,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("chatbot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("conversation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("request_correlation_id", sa.String(length=128), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model_name", sa.String(length=128), nullable=False),
        sa.Column(
            "billing_mode",
            sa.String(length=16),
            nullable=False,
            server_default="byok",
        ),
        sa.Column(
            "provider_cost_status",
            sa.String(length=32),
            nullable=False,
            server_default="customer_billed_unknown",
        ),
        sa.Column("delivery_mode", sa.String(length=16), nullable=False),
        sa.Column("outcome", sa.String(length=40), nullable=False),
        sa.Column(
            "usage_reported",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("input_tokens", sa.BigInteger(), nullable=True),
        sa.Column("output_tokens", sa.BigInteger(), nullable=True),
        sa.Column("cached_input_tokens", sa.BigInteger(), nullable=True),
        sa.Column("thinking_tokens", sa.BigInteger(), nullable=True),
        sa.Column("cache_creation_5m_tokens", sa.BigInteger(), nullable=True),
        sa.Column("cache_creation_1h_tokens", sa.BigInteger(), nullable=True),
        sa.Column("provider_error_class", sa.String(length=64), nullable=True),
        sa.Column(
            "reconciliation_required",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id", "organization_id", "chatbot_id"],
            [
                "conversations.id",
                "conversations.organization_id",
                "conversations.chatbot_id",
            ],
            ondelete="CASCADE",
            name="fk_byok_usage_conversation_identity",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "request_correlation_id",
            name="uq_byok_usage_org_req",
        ),
        sa.CheckConstraint(
            "provider IN ('gemini', 'openai', 'claude')",
            name="ck_byok_usage_provider",
        ),
        sa.CheckConstraint(
            "length(trim(model_name)) > 0",
            name="ck_byok_usage_model_non_empty",
        ),
        sa.CheckConstraint(
            "length(trim(request_correlation_id)) > 0",
            name="ck_byok_usage_req_non_empty",
        ),
        sa.CheckConstraint(
            "billing_mode = 'byok'",
            name="ck_byok_usage_billing_mode",
        ),
        sa.CheckConstraint(
            "provider_cost_status = 'customer_billed_unknown'",
            name="ck_byok_usage_cost_status",
        ),
        sa.CheckConstraint(
            "delivery_mode IN ('non_streaming', 'streaming')",
            name="ck_byok_usage_delivery_mode",
        ),
        sa.CheckConstraint(
            "outcome IN ('completed', 'pre_dispatch_failure', 'provider_failure', "
            "'partial_stream', 'timeout_or_cancelled', 'usage_missing_or_malformed', "
            "'persistence_failure')",
            name="ck_byok_usage_outcome",
        ),
        sa.CheckConstraint(
            "(input_tokens IS NULL OR input_tokens >= 0) AND "
            "(output_tokens IS NULL OR output_tokens >= 0) AND "
            "(cached_input_tokens IS NULL OR cached_input_tokens >= 0) AND "
            "(thinking_tokens IS NULL OR thinking_tokens >= 0) AND "
            "(cache_creation_5m_tokens IS NULL OR cache_creation_5m_tokens >= 0) AND "
            "(cache_creation_1h_tokens IS NULL OR cache_creation_1h_tokens >= 0)",
            name="ck_byok_usage_non_negative_tokens",
        ),
    )
    op.create_index("ix_byok_usage_records_organization_id", _TABLE_NAME, ["organization_id"])
    op.create_index("ix_byok_usage_org_created", _TABLE_NAME, ["organization_id", "created_at"])
    op.create_index(
        "ix_byok_usage_org_recon",
        _TABLE_NAME,
        ["organization_id", "reconciliation_required"],
    )

    op.execute(f"ALTER TABLE public.{_TABLE_NAME} OWNER TO aptlyst_migrator")
    op.execute(f"ALTER TABLE public.{_TABLE_NAME} ENABLE ROW LEVEL SECURITY")
    _revoke_table_from_known_roles(_TABLE_NAME)

    op.execute(
        f"""
        CREATE TRIGGER trg_byok_usage_records_append_only
            BEFORE UPDATE OR DELETE ON public.{_TABLE_NAME}
            FOR EACH ROW
            EXECUTE FUNCTION billing_ledger.prevent_append_only_mutation();
        """
    )


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS trg_byok_usage_records_append_only ON public.{_TABLE_NAME}")
    op.drop_index("ix_byok_usage_org_recon", table_name=_TABLE_NAME)
    op.drop_index("ix_byok_usage_org_created", table_name=_TABLE_NAME)
    op.drop_index("ix_byok_usage_records_organization_id", table_name=_TABLE_NAME)
    op.drop_table(_TABLE_NAME)
