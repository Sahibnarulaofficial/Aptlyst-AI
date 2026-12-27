"""Add persisted system_billing_principals table with least-privilege RLS.

Revision ID: d4e5f6a7b8c0
Revises: c3d4e5f6a7b9
Create Date: 2026-12-27 09:50:00

Authoritative identity registry for trusted system billing actors:
- `public.system_billing_principals` (RLS enabled, default-deny).
- Zero privileges for PUBLIC, anon, authenticated, service_role, or aptlyst_app.
- Read-only (`SELECT`) privilege + RLS policy for `aptlyst_billing`.
- Provisioning and revocation restricted to privileged migrator/owner roles.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "d4e5f6a7b8c0"
down_revision = "c3d4e5f6a7b9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "system_billing_principals",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("principal_type", sa.String(length=64), nullable=False),
        sa.Column("designated_role", sa.String(length=64), nullable=False),
        sa.Column("environment", sa.String(length=16), nullable=False),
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
            "id <> '00000000-0000-0000-0000-000000000000'::uuid",
            name="ck_system_billing_principals_non_nil_id",
        ),
        sa.CheckConstraint(
            "principal_type IN ('razorpay_test_bridge_worker', 'billing_lifecycle_worker')",
            name="ck_system_billing_principals_type",
        ),
        sa.CheckConstraint(
            "designated_role IN ('razorpay_test_bridge_worker', 'billing_lifecycle_worker')",
            name="ck_system_billing_principals_role",
        ),
        sa.CheckConstraint(
            "environment IN ('test', 'live')",
            name="ck_system_billing_principals_env",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'revoked')",
            name="ck_system_billing_principals_status",
        ),
        sa.CheckConstraint(
            "(status = 'active' AND revoked_at IS NULL) OR "
            "(status = 'revoked' AND revoked_at IS NOT NULL)",
            name="ck_system_billing_principals_revocation_state",
        ),
        sa.CheckConstraint(
            "length(trim(description)) > 0",
            name="ck_system_billing_principals_description_non_empty",
        ),
        sa.CheckConstraint(
            "length(trim(created_by)) > 0",
            name="ck_system_billing_principals_created_by_non_empty",
        ),
    )
    op.create_index(
        "ix_system_billing_principals_env_status",
        "system_billing_principals",
        ["id", "environment", "status"],
    )

    op.execute("ALTER TABLE public.system_billing_principals ENABLE ROW LEVEL SECURITY;")
    op.execute("REVOKE ALL ON TABLE public.system_billing_principals FROM PUBLIC;")

    # Revoke from optional Supabase / app roles if present, and grant SELECT-only to aptlyst_billing.
    op.execute(
        """
        DO $$
        DECLARE
            r text;
        BEGIN
            FOREACH r IN ARRAY ARRAY['anon', 'authenticated', 'service_role', 'aptlyst_app', 'aptlyst_billing'] LOOP
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
                    EXECUTE format('REVOKE ALL ON TABLE public.system_billing_principals FROM %I', r);
                END IF;
            END LOOP;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aptlyst_billing') THEN
                EXECUTE 'GRANT SELECT ON TABLE public.system_billing_principals TO aptlyst_billing';
                EXECUTE 'CREATE POLICY p_system_billing_principals_billing_select '
                        'ON public.system_billing_principals FOR SELECT TO aptlyst_billing USING (true)';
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
                  AND tablename = 'system_billing_principals'
                  AND policyname = 'p_system_billing_principals_billing_select'
            ) THEN
                DROP POLICY p_system_billing_principals_billing_select ON public.system_billing_principals;
            END IF;
        END $$;
        """
    )
    op.drop_index(
        "ix_system_billing_principals_env_status",
        table_name="system_billing_principals",
    )
    op.drop_table("system_billing_principals")
