"""Add persisted support_operators and append-only support_billing_audit_logs.

Revision ID: e5f6a7b8c9d1
Revises: d4e5f6a7b8c0
Create Date: 2026-12-27 10:05:00

Least-privilege human support authorization & audit trail (Stage F.6.6):
- `public.support_operators`: strictly separate from `system_billing_principals`
  (the Razorpay worker principal can never act as a human support operator).
  Read-only (`SELECT`) to `aptlyst_billing` under RLS; provisioning/revocation
  restricted to privileged migrator/owner roles.
- `public.support_billing_audit_logs`: append-only, tenant-safe audit records
  protected by an unconditional immutability trigger rejecting UPDATE/DELETE.
  `SELECT, INSERT` only for `aptlyst_billing` under RLS.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "e5f6a7b8c9d1"
down_revision = "d4e5f6a7b8c0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. public.support_operators
    op.create_table(
        "support_operators",
        sa.Column("user_id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'active'"),
        ),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by", sa.String(length=128), nullable=True),
        sa.Column("revocation_reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "user_id <> '00000000-0000-0000-0000-000000000000'::uuid",
            name="ck_support_operators_non_nil_user_id",
        ),
        sa.CheckConstraint(
            "role IN ('support_admin', 'billing_operator')",
            name="ck_support_operators_role",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'revoked')",
            name="ck_support_operators_status",
        ),
        sa.CheckConstraint(
            "(status = 'active' AND revoked_at IS NULL) OR "
            "(status = 'revoked' AND revoked_at IS NOT NULL)",
            name="ck_support_operators_revocation_state",
        ),
        sa.CheckConstraint(
            "length(trim(description)) > 0",
            name="ck_support_operators_description_non_empty",
        ),
        sa.CheckConstraint(
            "length(trim(created_by)) > 0",
            name="ck_support_operators_created_by_non_empty",
        ),
    )

    # 2. public.support_billing_audit_logs (append-only)
    op.create_table(
        "support_billing_audit_logs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("support_actor_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("support_actor_role", sa.String(length=32), nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("decision", sa.String(length=32), nullable=False),
        sa.Column("target_type", sa.String(length=32), nullable=False),
        sa.Column("target_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("previous_state", sa.String(length=64), nullable=True),
        sa.Column("resulting_state", sa.String(length=64), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("reference_id", sa.String(length=128), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_support_audit_org_idem",
        ),
        sa.CheckConstraint(
            "support_actor_role IN ('support_admin', 'billing_operator')",
            name="ck_support_audit_role",
        ),
        sa.CheckConstraint(
            "decision IN ('pending_review', 'approved', 'rejected', "
            "'awaiting_external_execution', 'completed', 'failed')",
            name="ck_support_audit_decision",
        ),
        sa.CheckConstraint(
            "target_type IN ('subscription', 'purchased_credits', 'session_pack', "
            "'dispute', 'refund_approval')",
            name="ck_support_audit_target_type",
        ),
        sa.CheckConstraint(
            "length(trim(action)) > 0 AND length(trim(resulting_state)) > 0 "
            "AND length(trim(reason)) > 0",
            name="ck_support_audit_non_empty_text",
        ),
    )
    op.create_index(
        "ix_support_billing_audit_logs_organization_id",
        "support_billing_audit_logs",
        ["organization_id"],
    )
    op.create_index(
        "ix_support_billing_audit_logs_target",
        "support_billing_audit_logs",
        ["target_type", "target_id"],
    )

    # 3. Unconditional append-only immutability trigger on support_billing_audit_logs
    op.execute(
        """
        CREATE OR REPLACE FUNCTION public.prevent_support_billing_audit_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'support_billing_audit_logs is append-only; % is prohibited', TG_OP;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_support_billing_audit_logs_immutable
        BEFORE UPDATE OR DELETE ON public.support_billing_audit_logs
        FOR EACH ROW
        EXECUTE FUNCTION public.prevent_support_billing_audit_mutation();
        """
    )

    # 4. Least-privilege RLS & grants
    for tbl in ("support_operators", "support_billing_audit_logs"):
        op.execute(f"ALTER TABLE public.{tbl} ENABLE ROW LEVEL SECURITY;")
        op.execute(f"REVOKE ALL ON TABLE public.{tbl} FROM PUBLIC;")

    op.execute(
        """
        DO $$
        DECLARE
            r text;
        BEGIN
            FOREACH r IN ARRAY ARRAY['anon', 'authenticated', 'service_role', 'aptlyst_app', 'aptlyst_billing'] LOOP
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
                    EXECUTE format('REVOKE ALL ON TABLE public.support_operators FROM %I', r);
                    EXECUTE format('REVOKE ALL ON TABLE public.support_billing_audit_logs FROM %I', r);
                END IF;
            END LOOP;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aptlyst_billing') THEN
                EXECUTE 'GRANT SELECT ON TABLE public.support_operators TO aptlyst_billing';
                EXECUTE 'CREATE POLICY p_support_operators_billing_select '
                        'ON public.support_operators FOR SELECT TO aptlyst_billing USING (true)';
                EXECUTE 'GRANT SELECT, INSERT ON TABLE public.support_billing_audit_logs TO aptlyst_billing';
                EXECUTE 'CREATE POLICY p_support_audit_billing_select '
                        'ON public.support_billing_audit_logs FOR SELECT TO aptlyst_billing USING (true)';
                EXECUTE 'CREATE POLICY p_support_audit_billing_insert '
                        'ON public.support_billing_audit_logs FOR INSERT TO aptlyst_billing WITH CHECK (true)';
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_policies
                WHERE schemaname = 'public'
                  AND tablename = 'support_billing_audit_logs'
                  AND policyname = 'p_support_audit_billing_insert'
            ) THEN
                DROP POLICY p_support_audit_billing_insert ON public.support_billing_audit_logs;
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_policies
                WHERE schemaname = 'public'
                  AND tablename = 'support_billing_audit_logs'
                  AND policyname = 'p_support_audit_billing_select'
            ) THEN
                DROP POLICY p_support_audit_billing_select ON public.support_billing_audit_logs;
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_policies
                WHERE schemaname = 'public'
                  AND tablename = 'support_operators'
                  AND policyname = 'p_support_operators_billing_select'
            ) THEN
                DROP POLICY p_support_operators_billing_select ON public.support_operators;
            END IF;
        END $$;
        """
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_support_billing_audit_logs_immutable "
        "ON public.support_billing_audit_logs;"
    )
    op.execute("DROP FUNCTION IF EXISTS public.prevent_support_billing_audit_mutation();")
    op.drop_index(
        "ix_support_billing_audit_logs_target",
        table_name="support_billing_audit_logs",
    )
    op.drop_index(
        "ix_support_billing_audit_logs_organization_id",
        table_name="support_billing_audit_logs",
    )
    op.drop_table("support_billing_audit_logs")
    op.drop_table("support_operators")
