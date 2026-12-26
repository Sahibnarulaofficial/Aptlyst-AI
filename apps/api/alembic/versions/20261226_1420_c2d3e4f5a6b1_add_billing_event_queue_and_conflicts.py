"""Add billing event queue lease fields and append-only conflict audit table (Stage F.5.5.2).

Revision ID: c2d3e4f5a6b1
Revises: b1c2d3e4f5a0
Create Date: 2026-12-26 14:20:00.000000+00:00

Additive only — zero destructive changes, zero backfills:
- Adds nullable `lease_token`, `lease_expires_at`, `next_retry_at`, `processed_at`
  to `public.internal_billing_events` with state/lease/retry CHECK constraints
  and partial claimable index `ix_internal_billing_events_claimable`.
- Creates append-only `public.internal_billing_event_conflicts` with hash
  checks, uniqueness on `(original_event_id, incoming_payload_sha256)`,
  UPDATE/DELETE immutability trigger, default-deny RLS, and revoked privileges.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c2d3e4f5a6b1"
down_revision: Union[str, None] = "b1c2d3e4f5a0"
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
    # 1. Nullable queue lease/scheduling columns on internal_billing_events (no backfill)
    op.add_column("internal_billing_events", sa.Column("lease_token", sa.UUID(), nullable=True))
    op.add_column("internal_billing_events", sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("internal_billing_events", sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("internal_billing_events", sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True))

    op.create_check_constraint(
        "ck_internal_billing_events_lease_pairing",
        "internal_billing_events",
        "(status = 'processing' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL) "
        "OR (status != 'processing' AND lease_token IS NULL AND lease_expires_at IS NULL)",
    )
    op.create_check_constraint(
        "ck_internal_billing_events_processed_at_terminal",
        "internal_billing_events",
        "processed_at IS NULL OR status IN ('applied', 'dead_letter', 'conflicting_payload')",
    )
    op.create_check_constraint(
        "ck_internal_billing_events_next_retry_state",
        "internal_billing_events",
        "next_retry_at IS NULL OR status = 'failed_retryable'",
    )
    op.create_index(
        "ix_internal_billing_events_claimable",
        "internal_billing_events",
        ["status", "next_retry_at", "lease_expires_at"],
        unique=False,
        postgresql_where=sa.text("status IN ('received', 'failed_retryable', 'processing')"),
    )

    # 2. Append-only conflict audit table
    op.create_table(
        "internal_billing_event_conflicts",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("original_event_id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("original_payload_sha256", sa.String(length=64), nullable=False),
        sa.Column("incoming_payload_sha256", sa.String(length=64), nullable=False),
        sa.Column("detected_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("conflict_reason", sa.String(length=128), nullable=False),
        sa.Column("source_reference", sa.String(length=128), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["original_event_id"], ["internal_billing_events.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint(
            "original_event_id",
            "incoming_payload_sha256",
            name="uq_ibe_conflicts_event_incoming",
        ),
        sa.CheckConstraint(
            "original_payload_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_ibe_conflicts_orig_sha256_hex",
        ),
        sa.CheckConstraint(
            "incoming_payload_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_ibe_conflicts_incoming_sha256_hex",
        ),
        sa.CheckConstraint(
            "incoming_payload_sha256 <> original_payload_sha256",
            name="ck_ibe_conflicts_hashes_differ",
        ),
        sa.CheckConstraint(
            "length(trim(conflict_reason)) > 0",
            name="ck_ibe_conflicts_reason_non_empty",
        ),
    )
    op.create_index(
        "ix_ibe_conflicts_original_event_id",
        "internal_billing_event_conflicts",
        ["original_event_id"],
        unique=False,
    )
    op.create_index(
        "ix_ibe_conflicts_organization_id",
        "internal_billing_event_conflicts",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_ibe_conflicts_org_detected",
        "internal_billing_event_conflicts",
        ["organization_id", "detected_at"],
        unique=False,
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION public.prevent_ibe_conflict_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'internal_billing_event_conflicts is append-only';
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_ibe_conflicts_append_only
        BEFORE UPDATE OR DELETE ON public.internal_billing_event_conflicts
        FOR EACH ROW
        EXECUTE FUNCTION public.prevent_ibe_conflict_mutation();
        """
    )

    op.execute("ALTER TABLE public.internal_billing_event_conflicts ENABLE ROW LEVEL SECURITY")
    _revoke_all_from_known_roles("public.internal_billing_event_conflicts")


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_ibe_conflicts_append_only ON public.internal_billing_event_conflicts")
    op.execute("DROP FUNCTION IF EXISTS public.prevent_ibe_conflict_mutation()")
    op.drop_index("ix_ibe_conflicts_org_detected", table_name="internal_billing_event_conflicts")
    op.drop_index("ix_ibe_conflicts_organization_id", table_name="internal_billing_event_conflicts")
    op.drop_index("ix_ibe_conflicts_original_event_id", table_name="internal_billing_event_conflicts")
    op.drop_table("internal_billing_event_conflicts")

    op.drop_index("ix_internal_billing_events_claimable", table_name="internal_billing_events")
    op.drop_constraint("ck_internal_billing_events_next_retry_state", "internal_billing_events", type_="check")
    op.drop_constraint("ck_internal_billing_events_processed_at_terminal", "internal_billing_events", type_="check")
    op.drop_constraint("ck_internal_billing_events_lease_pairing", "internal_billing_events", type_="check")
    op.drop_column("internal_billing_events", "processed_at")
    op.drop_column("internal_billing_events", "next_retry_at")
    op.drop_column("internal_billing_events", "lease_expires_at")
    op.drop_column("internal_billing_events", "lease_token")
