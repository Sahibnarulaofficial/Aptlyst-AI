"""Add internal_billing_events table and subscriptions.inactive_since (Stage F.5.4).

Revision ID: b1c2d3e4f5a0
Revises: a0b1c2d3e4f9
Create Date: 2026-12-26 14:05:00.000000+00:00

Additive only — zero destructive changes, zero historical backfills:
- Creates `public.internal_billing_events` with strict composite identity
  `(organization_id, environment, source, idempotency_key)`, SHA-256 payload
  digest check, status/environment/non-empty CHECK constraints, default-deny
  RLS, and revoked direct access for PUBLIC, anon, authenticated, service_role,
  aptlyst_app, and aptlyst_billing.
- Adds nullable `public.subscriptions.inactive_since` (`TIMESTAMPTZ NULL`) with
  no default or backfill as the future anchor for 10-day purchased-credit expiry.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "b1c2d3e4f5a0"
down_revision: Union[str, None] = "a0b1c2d3e4f9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _revoke_all_from_known_roles(obj_sql: str) -> None:
    op.execute(f"REVOKE ALL ON {obj_sql} FROM PUBLIC")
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
                    EXECUTE format('REVOKE ALL ON {obj_sql} FROM %I', r);
                END IF;
            END LOOP;
        END;
        $$;
        """
    )


def upgrade() -> None:
    # 1. Durable tenant- and environment-scoped internal billing events table
    op.create_table(
        "internal_billing_events",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("subscription_id", sa.UUID(), nullable=True),
        sa.Column("environment", sa.String(length=16), nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("payload_sha256", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), server_default="received", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["subscription_id"],
            ["subscriptions.id"],
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "environment",
            "source",
            "idempotency_key",
            name="uq_internal_billing_events_identity",
        ),
        sa.CheckConstraint(
            "environment IN ('test', 'live')",
            name="ck_internal_billing_events_environment",
        ),
        sa.CheckConstraint(
            "length(trim(source)) > 0",
            name="ck_internal_billing_events_source_non_empty",
        ),
        sa.CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_internal_billing_events_idempotency_non_empty",
        ),
        sa.CheckConstraint(
            "length(trim(event_type)) > 0",
            name="ck_internal_billing_events_event_type_non_empty",
        ),
        sa.CheckConstraint(
            "payload_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_internal_billing_events_payload_sha256_hex",
        ),
        sa.CheckConstraint(
            "status IN ('received', 'processing', 'applied', "
            "'failed_retryable', 'dead_letter', 'conflicting_payload')",
            name="ck_internal_billing_events_status",
        ),
        sa.CheckConstraint(
            "attempts >= 0",
            name="ck_internal_billing_events_attempts_non_negative",
        ),
    )
    op.create_index(
        "ix_internal_billing_events_organization_id",
        "internal_billing_events",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_internal_billing_events_subscription_id",
        "internal_billing_events",
        ["subscription_id"],
        unique=False,
    )
    op.create_index(
        "ix_internal_billing_events_org_status",
        "internal_billing_events",
        ["organization_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_internal_billing_events_env_created",
        "internal_billing_events",
        ["environment", "created_at"],
        unique=False,
    )

    # Default-deny RLS & least-privilege revocations matching Stage F.3 conventions
    op.execute("ALTER TABLE public.internal_billing_events ENABLE ROW LEVEL SECURITY")
    _revoke_all_from_known_roles("public.internal_billing_events")

    # 2. Nullable subscription inactivity anchor (no default, no backfill)
    op.add_column(
        "subscriptions",
        sa.Column("inactive_since", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("subscriptions", "inactive_since")
    op.drop_index("ix_internal_billing_events_env_created", table_name="internal_billing_events")
    op.drop_index("ix_internal_billing_events_org_status", table_name="internal_billing_events")
    op.drop_index("ix_internal_billing_events_subscription_id", table_name="internal_billing_events")
    op.drop_index("ix_internal_billing_events_organization_id", table_name="internal_billing_events")
    op.drop_table("internal_billing_events")
