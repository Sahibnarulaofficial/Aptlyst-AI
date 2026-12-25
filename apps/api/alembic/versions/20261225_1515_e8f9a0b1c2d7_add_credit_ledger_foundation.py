"""Add credit ledger database foundation (Stage 3C.1.2B.2).

Revision ID: e8f9a0b1c2d7
Revises: d7e8f9a0b1c6
Create Date: 2026-12-25 15:15:00.000000+00:00

Implements:
- Idempotent role creation for `aptlyst_migrator`, `aptlyst_app`, and `aptlyst_billing`
  (no passwords, runtime roles are non-owner and NOINHERIT, no membership in migrator).
- Dedicated `billing_ledger` schema owned by `aptlyst_migrator`.
- Core tables: `credit_accounts`, `credit_ledger_entries`, `credit_account_lifecycle_events`
  with full composite identity FKs, non-negative/balance invariants, and single-reversal index.
- Append-only enforcement triggers (`BEFORE UPDATE OR DELETE`, `BEFORE TRUNCATE`) on both
  `credit_ledger_entries` and `credit_account_lifecycle_events`.
- Bidirectional 1:1 expiry integrity (`BEFORE INSERT` lifecycle validator +
  `DEFERRABLE INITIALLY DEFERRED` constraint trigger on `credit_ledger_entries`).
- B.1.8 NO-DIRECT-READ default-deny RLS with zero direct privileges for
  PUBLIC, anon, authenticated, aptlyst_app, aptlyst_billing, and service_role.

Explicitly deferred (NOT in this migration):
- HMAC keys table, token verification, accounting RPCs, read RPCs, and runtime integration.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "e8f9a0b1c2d7"
down_revision: Union[str, None] = "d7e8f9a0b1c6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _revoke_all_from_known_roles(obj_sql: str, *, is_function: bool = False) -> None:
    """Safely REVOKE ALL from standard roles and any optional Supabase/custom roles that exist."""
    prefix = "REVOKE ALL ON FUNCTION" if is_function else "REVOKE ALL ON"
    op.execute(f"{prefix} {obj_sql} FROM PUBLIC")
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
                    EXECUTE format('{prefix} {obj_sql} FROM %I', r);
                END IF;
            END LOOP;
        END;
        $$;
        """
    )


def upgrade() -> None:
    # 1. Idempotently ensure custom roles exist (NO passwords, NO inheritance, NO membership)
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'aptlyst_migrator') THEN
                CREATE ROLE aptlyst_migrator NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'aptlyst_app') THEN
                CREATE ROLE aptlyst_app NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'aptlyst_billing') THEN
                CREATE ROLE aptlyst_billing NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
            END IF;
        END;
        $$;
        """
    )

    # 2. Create dedicated trusted schema owned by aptlyst_migrator
    op.execute("CREATE SCHEMA IF NOT EXISTS billing_ledger AUTHORIZATION aptlyst_migrator")
    _revoke_all_from_known_roles("SCHEMA billing_ledger")

    # 3. Create public.credit_accounts
    op.create_table(
        "credit_accounts",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("billing_period_id", sa.UUID(), nullable=False),
        sa.Column("pool_type", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="active", nullable=False),
        sa.Column("granted_credits", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("consumed_credits", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("reserved_credits", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("expired_credits", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("absorbed_overrun_credits", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("expired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expiry_idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["billing_period_id"], ["organization_billing_periods.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint(
            "id", "organization_id", "billing_period_id", "pool_type",
            name="uq_credit_accounts_identity",
        ),
        sa.UniqueConstraint(
            "organization_id", "billing_period_id", "pool_type",
            name="uq_credit_accounts_org_period_pool",
        ),
        sa.CheckConstraint("length(trim(pool_type)) > 0", name="ck_credit_accounts_pool_type_non_empty"),
        sa.CheckConstraint("status IN ('active', 'closing', 'closed')", name="ck_credit_accounts_status"),
        sa.CheckConstraint(
            "granted_credits >= 0 AND consumed_credits >= 0 AND reserved_credits >= 0 "
            "AND expired_credits >= 0 AND absorbed_overrun_credits >= 0",
            name="ck_credit_accounts_counters_non_negative",
        ),
        sa.CheckConstraint(
            "granted_credits >= consumed_credits + reserved_credits + expired_credits",
            name="ck_credit_accounts_available_non_negative",
        ),
        sa.CheckConstraint(
            "status = 'active' OR (granted_credits - consumed_credits - reserved_credits - expired_credits) = 0",
            name="ck_credit_accounts_non_active_zero_available",
        ),
        sa.CheckConstraint(
            "status <> 'closed' OR reserved_credits = 0",
            name="ck_credit_accounts_closed_zero_reserved",
        ),
    )
    op.create_index("ix_credit_accounts_organization_id", "credit_accounts", ["organization_id"])
    op.create_index("ix_credit_accounts_billing_period_id", "credit_accounts", ["billing_period_id"])
    op.create_index(
        "uq_credit_accounts_org_expiry_idem",
        "credit_accounts",
        ["organization_id", "expiry_idempotency_key"],
        unique=True,
        postgresql_where=sa.text("expiry_idempotency_key IS NOT NULL"),
    )

    # 4. Create public.credit_ledger_entries
    op.create_table(
        "credit_ledger_entries",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("credit_account_id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("billing_period_id", sa.UUID(), nullable=False),
        sa.Column("pool_type", sa.String(length=32), nullable=False),
        sa.Column("entry_type", sa.String(length=24), nullable=False),
        sa.Column("amount_credits", sa.BigInteger(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("generation_task_id", sa.UUID(), nullable=True),
        sa.Column("reverses_entry_id", sa.UUID(), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=True),
        sa.Column("model_name", sa.String(length=128), nullable=True),
        sa.Column("conversion_version", sa.String(length=32), nullable=True),
        sa.Column("reconciliation_required", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("actor_user_id", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["credit_account_id", "organization_id", "billing_period_id", "pool_type"],
            [
                "credit_accounts.id",
                "credit_accounts.organization_id",
                "credit_accounts.billing_period_id",
                "credit_accounts.pool_type",
            ],
            ondelete="RESTRICT",
            name="fk_credit_ledger_account_full_identity",
        ),
        sa.UniqueConstraint(
            "id", "credit_account_id", "organization_id", "billing_period_id", "pool_type",
            name="uq_credit_ledger_full_identity",
        ),
        sa.UniqueConstraint(
            "organization_id", "idempotency_key",
            name="uq_credit_ledger_org_idempotency_key",
        ),
        sa.ForeignKeyConstraint(
            ["reverses_entry_id", "credit_account_id", "organization_id", "billing_period_id", "pool_type"],
            [
                "credit_ledger_entries.id",
                "credit_ledger_entries.credit_account_id",
                "credit_ledger_entries.organization_id",
                "credit_ledger_entries.billing_period_id",
                "credit_ledger_entries.pool_type",
            ],
            ondelete="RESTRICT",
            name="fk_credit_ledger_reverses_full_identity",
        ),
        sa.CheckConstraint(
            "entry_type IN ("
            "'trial_grant', 'renewal_grant', 'reserve', 'consume', "
            "'release', 'release_and_expire', 'expiry', 'overrun', 'reversal'"
            ")",
            name="ck_credit_ledger_entry_type",
        ),
        sa.CheckConstraint("amount_credits > 0", name="ck_credit_ledger_amount_positive"),
        sa.CheckConstraint("length(trim(idempotency_key)) > 0", name="ck_credit_ledger_idempotency_non_empty"),
        sa.CheckConstraint(
            "(entry_type = 'reversal' AND reverses_entry_id IS NOT NULL AND reverses_entry_id <> id) "
            "OR (entry_type <> 'reversal' AND reverses_entry_id IS NULL)",
            name="ck_credit_ledger_reversal_pairing",
        ),
    )
    op.create_index("ix_credit_ledger_entries_credit_account_id", "credit_ledger_entries", ["credit_account_id"])
    op.create_index("ix_credit_ledger_entries_organization_id", "credit_ledger_entries", ["organization_id"])
    op.create_index("ix_credit_ledger_entries_billing_period_id", "credit_ledger_entries", ["billing_period_id"])
    op.create_index("ix_credit_ledger_entries_generation_task_id", "credit_ledger_entries", ["generation_task_id"])
    op.create_index(
        "uq_credit_ledger_single_reversal",
        "credit_ledger_entries",
        ["reverses_entry_id"],
        unique=True,
        postgresql_where=sa.text("entry_type = 'reversal'"),
    )
    op.create_index(
        "ix_credit_ledger_account_created",
        "credit_ledger_entries",
        ["credit_account_id", "created_at", "id"],
    )

    # 5. Create public.credit_account_lifecycle_events
    op.create_table(
        "credit_account_lifecycle_events",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("credit_account_id", sa.UUID(), nullable=False),
        sa.Column("billing_period_id", sa.UUID(), nullable=False),
        sa.Column("pool_type", sa.String(length=32), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("previous_status", sa.String(length=16), nullable=True),
        sa.Column("new_status", sa.String(length=16), nullable=False),
        sa.Column("expired_amount", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("ledger_entry_id", sa.UUID(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("context_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("auth_key_id", sa.String(length=32), nullable=False),
        sa.Column("actor_role", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["credit_account_id", "organization_id", "billing_period_id", "pool_type"],
            [
                "credit_accounts.id",
                "credit_accounts.organization_id",
                "credit_accounts.billing_period_id",
                "credit_accounts.pool_type",
            ],
            ondelete="RESTRICT",
            name="fk_lifecycle_account_full_identity",
        ),
        sa.ForeignKeyConstraint(
            ["ledger_entry_id", "credit_account_id", "organization_id", "billing_period_id", "pool_type"],
            [
                "credit_ledger_entries.id",
                "credit_ledger_entries.credit_account_id",
                "credit_ledger_entries.organization_id",
                "credit_ledger_entries.billing_period_id",
                "credit_ledger_entries.pool_type",
            ],
            ondelete="RESTRICT",
            name="fk_lifecycle_ledger_full_identity",
        ),
        sa.UniqueConstraint(
            "organization_id", "idempotency_key",
            name="uq_credit_lifecycle_org_idempotency",
        ),
        sa.CheckConstraint(
            "event_type IN ('provisioned', 'expired_to_closing', 'expired_to_closed', 'closed_on_final_settlement')",
            name="ck_lifecycle_event_type",
        ),
        sa.CheckConstraint(
            "previous_status IS NULL OR previous_status IN ('active', 'closing', 'closed')",
            name="ck_lifecycle_previous_status",
        ),
        sa.CheckConstraint("new_status IN ('active', 'closing', 'closed')", name="ck_lifecycle_new_status"),
        sa.CheckConstraint("expired_amount >= 0", name="ck_lifecycle_expired_amount_non_negative"),
        sa.CheckConstraint(
            "(expired_amount > 0 AND ledger_entry_id IS NOT NULL) "
            "OR (expired_amount = 0 AND ledger_entry_id IS NULL)",
            name="ck_lifecycle_expiry_ledger_link",
        ),
        sa.CheckConstraint("length(trim(idempotency_key)) > 0", name="ck_lifecycle_idempotency_non_empty"),
    )
    op.create_index("ix_credit_account_lifecycle_events_organization_id", "credit_account_lifecycle_events", ["organization_id"])
    op.create_index("ix_credit_account_lifecycle_events_credit_account_id", "credit_account_lifecycle_events", ["credit_account_id"])
    op.create_index("ix_credit_account_lifecycle_events_billing_period_id", "credit_account_lifecycle_events", ["billing_period_id"])
    op.create_index(
        "uq_credit_lifecycle_single_ledger_entry",
        "credit_account_lifecycle_events",
        ["ledger_entry_id"],
        unique=True,
        postgresql_where=sa.text("ledger_entry_id IS NOT NULL"),
    )
    op.create_index(
        "ix_credit_lifecycle_account_created",
        "credit_account_lifecycle_events",
        ["credit_account_id", "created_at", "id"],
    )

    # 6. Transfer table ownership to aptlyst_migrator
    op.execute("ALTER TABLE public.credit_accounts OWNER TO aptlyst_migrator")
    op.execute("ALTER TABLE public.credit_ledger_entries OWNER TO aptlyst_migrator")
    op.execute("ALTER TABLE public.credit_account_lifecycle_events OWNER TO aptlyst_migrator")

    # 7. Append-only & bidirectional 1:1 expiry trigger functions (SECURITY DEFINER, empty search_path)
    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.prevent_append_only_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        BEGIN
            RAISE EXCEPTION 'Immutability violation: %.% is strictly append-only; % is prohibited',
                TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_OP;
        END;
        $$;
        """
    )
    op.execute("ALTER FUNCTION billing_ledger.prevent_append_only_mutation() OWNER TO aptlyst_migrator")
    _revoke_all_from_known_roles("billing_ledger.prevent_append_only_mutation()", is_function=True)

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.validate_lifecycle_event_insert()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_entry_type     varchar(24);
            v_amount_credits bigint;
        BEGIN
            IF NEW.ledger_entry_id IS NULL THEN
                RETURN NEW;
            END IF;

            SELECT entry_type, amount_credits
              INTO v_entry_type, v_amount_credits
              FROM public.credit_ledger_entries
             WHERE id                = NEW.ledger_entry_id
               AND credit_account_id = NEW.credit_account_id
               AND organization_id   = NEW.organization_id
               AND billing_period_id = NEW.billing_period_id
               AND pool_type         = NEW.pool_type;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'Lifecycle event references missing or mismatched ledger entry %',
                    NEW.ledger_entry_id;
            END IF;
            IF v_entry_type <> 'expiry' THEN
                RAISE EXCEPTION 'Lifecycle event ledger link must reference entry_type=expiry, got %',
                    v_entry_type;
            END IF;
            IF v_amount_credits <> NEW.expired_amount THEN
                RAISE EXCEPTION 'Lifecycle expired_amount (%) must equal ledger amount_credits (%)',
                    NEW.expired_amount, v_amount_credits;
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute("ALTER FUNCTION billing_ledger.validate_lifecycle_event_insert() OWNER TO aptlyst_migrator")
    _revoke_all_from_known_roles("billing_ledger.validate_lifecycle_event_insert()", is_function=True)

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.assert_expiry_has_lifecycle_event()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_count bigint;
        BEGIN
            SELECT pg_catalog.count(*)
              INTO v_count
              FROM public.credit_account_lifecycle_events
             WHERE ledger_entry_id   = NEW.id
               AND credit_account_id = NEW.credit_account_id
               AND organization_id   = NEW.organization_id
               AND billing_period_id = NEW.billing_period_id
               AND pool_type         = NEW.pool_type
               AND expired_amount    = NEW.amount_credits
               AND event_type IN ('expired_to_closing', 'expired_to_closed');

            IF v_count <> 1 THEN
                RAISE EXCEPTION
                    'Expiry ledger entry % must have exactly 1 matching lifecycle event at commit, found %',
                    NEW.id, v_count;
            END IF;
            RETURN NULL;
        END;
        $$;
        """
    )
    op.execute("ALTER FUNCTION billing_ledger.assert_expiry_has_lifecycle_event() OWNER TO aptlyst_migrator")
    _revoke_all_from_known_roles("billing_ledger.assert_expiry_has_lifecycle_event()", is_function=True)

    # 8. Attach triggers
    op.execute(
        """
        CREATE TRIGGER trg_credit_ledger_immutable
            BEFORE UPDATE OR DELETE ON public.credit_ledger_entries
            FOR EACH ROW EXECUTE FUNCTION billing_ledger.prevent_append_only_mutation();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_credit_ledger_no_truncate
            BEFORE TRUNCATE ON public.credit_ledger_entries
            FOR EACH STATEMENT EXECUTE FUNCTION billing_ledger.prevent_append_only_mutation();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_credit_lifecycle_immutable
            BEFORE UPDATE OR DELETE ON public.credit_account_lifecycle_events
            FOR EACH ROW EXECUTE FUNCTION billing_ledger.prevent_append_only_mutation();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_credit_lifecycle_no_truncate
            BEFORE TRUNCATE ON public.credit_account_lifecycle_events
            FOR EACH STATEMENT EXECUTE FUNCTION billing_ledger.prevent_append_only_mutation();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_credit_lifecycle_validate_insert
            BEFORE INSERT ON public.credit_account_lifecycle_events
            FOR EACH ROW EXECUTE FUNCTION billing_ledger.validate_lifecycle_event_insert();
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER trg_credit_ledger_expiry_requires_lifecycle
            AFTER INSERT ON public.credit_ledger_entries
            DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW
            WHEN (NEW.entry_type = 'expiry')
            EXECUTE FUNCTION billing_ledger.assert_expiry_has_lifecycle_event();
        """
    )

    # 9. Enable default-deny RLS and REVOKE ALL privileges (B.1.8 NO-DIRECT-READ)
    op.execute("ALTER TABLE public.credit_accounts ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.credit_ledger_entries ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.credit_account_lifecycle_events ENABLE ROW LEVEL SECURITY")

    _revoke_all_from_known_roles("public.credit_accounts")
    _revoke_all_from_known_roles("public.credit_ledger_entries")
    _revoke_all_from_known_roles("public.credit_account_lifecycle_events")


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_credit_ledger_expiry_requires_lifecycle ON public.credit_ledger_entries")
    op.execute("DROP TRIGGER IF EXISTS trg_credit_lifecycle_validate_insert ON public.credit_account_lifecycle_events")
    op.execute("DROP TRIGGER IF EXISTS trg_credit_lifecycle_no_truncate ON public.credit_account_lifecycle_events")
    op.execute("DROP TRIGGER IF EXISTS trg_credit_lifecycle_immutable ON public.credit_account_lifecycle_events")
    op.execute("DROP TRIGGER IF EXISTS trg_credit_ledger_no_truncate ON public.credit_ledger_entries")
    op.execute("DROP TRIGGER IF EXISTS trg_credit_ledger_immutable ON public.credit_ledger_entries")

    op.drop_table("credit_account_lifecycle_events")
    op.drop_table("credit_ledger_entries")
    op.drop_table("credit_accounts")

    op.execute("DROP FUNCTION IF EXISTS billing_ledger.assert_expiry_has_lifecycle_event()")
    op.execute("DROP FUNCTION IF EXISTS billing_ledger.validate_lifecycle_event_insert()")
    op.execute("DROP FUNCTION IF EXISTS billing_ledger.prevent_append_only_mutation()")
    op.execute("DROP SCHEMA IF EXISTS billing_ledger")
    # Roles are intentionally NOT dropped on downgrade to avoid breaking shared environments.
