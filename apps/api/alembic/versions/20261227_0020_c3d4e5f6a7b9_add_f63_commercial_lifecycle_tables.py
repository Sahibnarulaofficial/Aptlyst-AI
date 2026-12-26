"""Add Stage F.6.3 commercial lifecycle tables, columns, and safe partial reversal RPC.

Revision ID: c3d4e5f6a7b9
Revises: b2c3d4e5f6a8
Create Date: 2026-12-27 00:20:00

Preserves ALL existing constraints and tests (including `uq_credit_ledger_single_reversal`
and `billing_ledger.reverse_ledger_entry`). Adds:
- `public.subscriptions`: `pending_plan_tier`, `pending_plan_effective_at`,
  `dispute_frozen`, `dispute_status`.
- `public.conversation_sessions`: `released_at`, `release_reason`,
  `release_idempotency_key`, and `'released'` in `ck_conv_sessions_status`.
- `public.billing_refund_approvals` (RLS enabled, default-deny).
- `public.credit_ledger_reversals` (RLS enabled, default-deny, append-only).
- `public.billing_disputes` (RLS enabled, default-deny).
- `billing_ledger.apply_credit_reversal(...)` (`SECURITY DEFINER`, `OWNER TO aptlyst_migrator`,
  `SET search_path = ''`, `EXECUTE` only to `aptlyst_billing`).
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "c3d4e5f6a7b9"
down_revision = "b2c3d4e5f6a8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Additive columns on public.subscriptions
    op.add_column("subscriptions", sa.Column("pending_plan_tier", sa.String(length=32), nullable=True))
    op.add_column(
        "subscriptions",
        sa.Column("pending_plan_effective_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "subscriptions",
        sa.Column("dispute_frozen", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column("subscriptions", sa.Column("dispute_status", sa.String(length=32), nullable=True))
    op.create_check_constraint(
        "ck_subscriptions_dispute_status",
        "subscriptions",
        "dispute_status IS NULL OR dispute_status IN ('open', 'won', 'lost')",
    )

    # 2. Additive session release provenance on public.conversation_sessions
    op.add_column(
        "conversation_sessions",
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "conversation_sessions",
        sa.Column("release_reason", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "conversation_sessions",
        sa.Column("release_idempotency_key", sa.String(length=128), nullable=True),
    )
    op.drop_constraint("ck_conv_sessions_status", "conversation_sessions", type_="check")
    op.create_check_constraint(
        "ck_conv_sessions_status",
        "conversation_sessions",
        "status IN ('active', 'expired', 'released')",
    )
    op.create_index(
        "uq_conv_sessions_org_release_idem",
        "conversation_sessions",
        ["organization_id", "release_idempotency_key"],
        unique=True,
        postgresql_where=sa.text("release_idempotency_key IS NOT NULL"),
    )

    # 3. public.billing_refund_approvals (default-deny)
    op.create_table(
        "billing_refund_approvals",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("refund_scope", sa.String(length=32), nullable=False),
        sa.Column("target_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("requested_amount", sa.BigInteger(), nullable=False),
        sa.Column("approved_amount", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("approved_by_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="approved"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_billing_refund_approvals_org_idem",
        ),
        sa.CheckConstraint(
            "refund_scope IN ('subscription', 'purchased_credits', 'session_pack')",
            name="ck_billing_refund_approvals_scope",
        ),
        sa.CheckConstraint(
            "requested_amount >= 0 AND approved_amount >= 0 AND approved_amount <= requested_amount",
            name="ck_billing_refund_approvals_amounts",
        ),
        sa.CheckConstraint(
            "length(trim(reason)) > 0",
            name="ck_billing_refund_approvals_reason_non_empty",
        ),
        sa.CheckConstraint(
            "status IN ('approved', 'applied')",
            name="ck_billing_refund_approvals_status",
        ),
    )
    op.create_index(
        "ix_billing_refund_approvals_organization_id",
        "billing_refund_approvals",
        ["organization_id"],
    )

    # 4. public.credit_ledger_reversals (append-only, default-deny)
    op.create_table(
        "credit_ledger_reversals",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("credit_account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("billing_period_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("pool_type", sa.String(length=32), nullable=False),
        sa.Column("original_entry_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("requested_amount_credits", sa.BigInteger(), nullable=False),
        sa.Column("applied_amount_credits", sa.BigInteger(), nullable=False),
        sa.Column("shortfall_amount_credits", sa.BigInteger(), nullable=False),
        sa.Column("account_status_at_reversal", sa.String(length=16), nullable=False),
        sa.Column(
            "reconciliation_required",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("actor_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "approval_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("billing_refund_approvals.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("auth_key_id", sa.String(length=32), nullable=False),
        sa.Column("actor_role", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["original_entry_id", "credit_account_id", "organization_id", "billing_period_id", "pool_type"],
            [
                "credit_ledger_entries.id",
                "credit_ledger_entries.credit_account_id",
                "credit_ledger_entries.organization_id",
                "credit_ledger_entries.billing_period_id",
                "credit_ledger_entries.pool_type",
            ],
            ondelete="RESTRICT",
            name="fk_credit_reversals_original_entry_identity",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_credit_reversals_org_idem",
        ),
        sa.CheckConstraint(
            "requested_amount_credits > 0 AND applied_amount_credits >= 0 "
            "AND shortfall_amount_credits >= 0 "
            "AND requested_amount_credits = applied_amount_credits + shortfall_amount_credits",
            name="ck_credit_reversals_amount_balance",
        ),
        sa.CheckConstraint(
            "account_status_at_reversal IN ('active', 'closing', 'closed')",
            name="ck_credit_reversals_acct_status",
        ),
        sa.CheckConstraint(
            "length(trim(reason)) > 0",
            name="ck_credit_reversals_reason_non_empty",
        ),
    )
    op.create_index("ix_credit_reversals_organization_id", "credit_ledger_reversals", ["organization_id"])
    op.create_index("ix_credit_reversals_credit_account_id", "credit_ledger_reversals", ["credit_account_id"])
    op.create_index("ix_credit_reversals_billing_period_id", "credit_ledger_reversals", ["billing_period_id"])
    op.create_index(
        "ix_credit_reversals_original_entry",
        "credit_ledger_reversals",
        ["original_entry_id", "created_at"],
    )

    # 5. public.billing_disputes (default-deny)
    op.create_table(
        "billing_disputes",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "subscription_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("subscriptions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("provider_dispute_id", sa.String(length=128), nullable=False),
        sa.Column("environment", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="open"),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("frozen_credit_micros", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("frozen_sessions", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column(
            "opened_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_billing_disputes_org_idem",
        ),
        sa.UniqueConstraint(
            "provider",
            "environment",
            "provider_dispute_id",
            name="uq_billing_disputes_provider_ref",
        ),
        sa.CheckConstraint("environment IN ('test', 'live')", name="ck_billing_disputes_env"),
        sa.CheckConstraint("status IN ('open', 'won', 'lost')", name="ck_billing_disputes_status"),
        sa.CheckConstraint(
            "frozen_credit_micros >= 0 AND frozen_sessions >= 0",
            name="ck_billing_disputes_frozen_non_neg",
        ),
        sa.CheckConstraint(
            "length(trim(reason)) > 0",
            name="ck_billing_disputes_reason_non_empty",
        ),
    )
    op.create_index("ix_billing_disputes_organization_id", "billing_disputes", ["organization_id"])
    op.create_index("ix_billing_disputes_subscription_id", "billing_disputes", ["subscription_id"])

    # Enable RLS (default-deny) & revoke public access on all 3 new tables
    for tbl in ("billing_refund_approvals", "credit_ledger_reversals", "billing_disputes"):
        op.execute(f"ALTER TABLE public.{tbl} ENABLE ROW LEVEL SECURITY;")
        op.execute(f"REVOKE ALL ON TABLE public.{tbl} FROM PUBLIC;")

    # Least-privilege ownership grants & RLS policies for aptlyst_migrator (used by SECURITY DEFINER RPC)
    op.execute(
        "GRANT SELECT, INSERT ON TABLE public.credit_ledger_reversals TO aptlyst_migrator;"
    )
    op.execute(
        "CREATE POLICY p_credit_reversals_migrator_select "
        "ON public.credit_ledger_reversals FOR SELECT TO aptlyst_migrator USING (true);"
    )
    op.execute(
        "CREATE POLICY p_credit_reversals_migrator_insert "
        "ON public.credit_ledger_reversals FOR INSERT TO aptlyst_migrator WITH CHECK (true);"
    )

    # 6. Atomic partial/cumulative reversal RPC with balance adjustment + shortfall tracking
    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.apply_credit_reversal(
            p_organization_id       uuid,
            p_credit_account_id     uuid,
            p_billing_period_id     uuid,
            p_pool_type             varchar(32),
            p_original_entry_id     uuid,
            p_requested_amount      bigint,
            p_idempotency_key       varchar(128),
            p_reason                text,
            p_actor_user_id         uuid,
            p_approval_id           uuid,
            p_auth_token            text
        )
        RETURNS public.credit_ledger_reversals
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_key_id         varchar(32);
            v_account        public.credit_accounts%ROWTYPE;
            v_original_amt   bigint;
            v_already_rev    bigint;
            v_available      bigint;
            v_applied        bigint;
            v_shortfall      bigint;
            v_row            public.credit_ledger_reversals%ROWTYPE;
        BEGIN
            IF p_requested_amount IS NULL OR p_requested_amount <= 0 THEN
                RAISE EXCEPTION 'requested_amount must be strictly positive';
            END IF;
            IF p_reason IS NULL OR pg_catalog.length(pg_catalog.btrim(p_reason)) = 0 THEN
                RAISE EXCEPTION 'reason is required for apply_credit_reversal';
            END IF;

            v_key_id := billing_ledger._verify_admin_token(
                p_auth_token, 'reversal',
                p_organization_id, p_credit_account_id, p_billing_period_id,
                p_pool_type, p_requested_amount, p_idempotency_key,
                p_original_entry_id, p_reason, p_actor_user_id
            );

            v_account := billing_ledger._lock_period_and_account(
                p_organization_id, p_credit_account_id, p_billing_period_id, p_pool_type
            );

            SELECT *
              INTO v_row
              FROM public.credit_ledger_reversals r
             WHERE r.organization_id = p_organization_id
               AND r.idempotency_key = p_idempotency_key;
            IF FOUND THEN
                IF v_row.original_entry_id IS DISTINCT FROM p_original_entry_id
                   OR v_row.requested_amount_credits IS DISTINCT FROM p_requested_amount THEN
                    RAISE EXCEPTION 'Idempotency key conflict on credit reversal';
                END IF;
                RETURN v_row;
            END IF;

            SELECT e.amount_credits
              INTO v_original_amt
              FROM public.credit_ledger_entries e
             WHERE e.id                = p_original_entry_id
               AND e.credit_account_id = p_credit_account_id
               AND e.organization_id   = p_organization_id
               AND e.billing_period_id = p_billing_period_id
               AND e.pool_type         = p_pool_type;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Original ledger entry not found for account identity';
            END IF;

            SELECT COALESCE(SUM(r.requested_amount_credits), 0)
              INTO v_already_rev
              FROM public.credit_ledger_reversals r
             WHERE r.original_entry_id = p_original_entry_id;

            IF (v_already_rev + p_requested_amount) > v_original_amt THEN
                RAISE EXCEPTION 'Cumulative reversals exceed original entry amount';
            END IF;

            v_available := v_account.granted_credits
                         - v_account.consumed_credits
                         - v_account.reserved_credits
                         - v_account.expired_credits;
            IF v_available < 0 THEN
                v_available := 0;
            END IF;

            IF v_account.status = 'closed' THEN
                -- Never reopen a closed account; record reversal shortfall for reconciliation.
                v_applied := 0;
            ELSE
                v_applied := LEAST(p_requested_amount, v_available);
            END IF;
            v_shortfall := p_requested_amount - v_applied;

            IF v_applied > 0 THEN
                UPDATE public.credit_accounts
                   SET granted_credits = granted_credits - v_applied,
                       updated_at = pg_catalog.clock_timestamp()
                 WHERE id = v_account.id;
            END IF;

            INSERT INTO public.credit_ledger_reversals (
                id, organization_id, credit_account_id, billing_period_id,
                pool_type, original_entry_id, requested_amount_credits,
                applied_amount_credits, shortfall_amount_credits,
                account_status_at_reversal, reconciliation_required,
                idempotency_key, reason, actor_user_id, approval_id,
                auth_key_id, actor_role, created_at
            ) VALUES (
                pg_catalog.gen_random_uuid(),
                p_organization_id, p_credit_account_id, p_billing_period_id,
                p_pool_type, p_original_entry_id, p_requested_amount,
                v_applied, v_shortfall,
                v_account.status, (v_shortfall > 0),
                p_idempotency_key, p_reason, p_actor_user_id, p_approval_id,
                v_key_id, current_user, pg_catalog.clock_timestamp()
            )
            RETURNING * INTO v_row;

            RETURN v_row;
        END;
        $$;
        """
    )
    op.execute(
        "ALTER FUNCTION billing_ledger.apply_credit_reversal("
        "uuid, uuid, uuid, varchar, uuid, bigint, varchar, text, uuid, uuid, text) "
        "OWNER TO aptlyst_migrator;"
    )
    op.execute(
        "REVOKE ALL ON FUNCTION billing_ledger.apply_credit_reversal("
        "uuid, uuid, uuid, varchar, uuid, bigint, varchar, text, uuid, uuid, text) "
        "FROM PUBLIC;"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION billing_ledger.apply_credit_reversal("
        "uuid, uuid, uuid, varchar, uuid, bigint, varchar, text, uuid, uuid, text) "
        "TO aptlyst_billing;"
    )


def downgrade() -> None:
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger.apply_credit_reversal("
        "uuid, uuid, uuid, varchar, uuid, bigint, varchar, text, uuid, uuid, text);"
    )
    op.drop_index("ix_billing_disputes_subscription_id", table_name="billing_disputes")
    op.drop_index("ix_billing_disputes_organization_id", table_name="billing_disputes")
    op.drop_table("billing_disputes")

    op.drop_index("ix_credit_reversals_original_entry", table_name="credit_ledger_reversals")
    op.drop_index("ix_credit_reversals_billing_period_id", table_name="credit_ledger_reversals")
    op.drop_index("ix_credit_reversals_credit_account_id", table_name="credit_ledger_reversals")
    op.drop_index("ix_credit_reversals_organization_id", table_name="credit_ledger_reversals")
    op.drop_table("credit_ledger_reversals")

    op.drop_index(
        "ix_billing_refund_approvals_organization_id",
        table_name="billing_refund_approvals",
    )
    op.drop_table("billing_refund_approvals")

    op.drop_index("uq_conv_sessions_org_release_idem", table_name="conversation_sessions")
    op.drop_constraint("ck_conv_sessions_status", "conversation_sessions", type_="check")
    op.create_check_constraint(
        "ck_conv_sessions_status",
        "conversation_sessions",
        "status IN ('active', 'expired')",
    )
    op.drop_column("conversation_sessions", "release_idempotency_key")
    op.drop_column("conversation_sessions", "release_reason")
    op.drop_column("conversation_sessions", "released_at")

    op.drop_constraint("ck_subscriptions_dispute_status", "subscriptions", type_="check")
    op.drop_column("subscriptions", "dispute_status")
    op.drop_column("subscriptions", "dispute_frozen")
    op.drop_column("subscriptions", "pending_plan_effective_at")
    op.drop_column("subscriptions", "pending_plan_tier")
