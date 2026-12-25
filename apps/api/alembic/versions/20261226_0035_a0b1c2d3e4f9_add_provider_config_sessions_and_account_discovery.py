"""Add chatbot provider config, session accounting, and credit account discovery RPC (Stage F.3).

Revision ID: a0b1c2d3e4f9
Revises: f9a0b1c2d3e8
Create Date: 2026-12-26 00:35:00.000000+00:00

Implements (additive only — zero destructive changes):
- Composite identity unique constraints on existing parent tables:
  - `organization_ai_provider_keys(id, organization_id, provider)`
  - `conversations(id, organization_id, chatbot_id)`
- New default-deny RLS tables:
  - `public.chatbot_provider_configs` (1:1 per chatbot, managed vs BYOK, DB trigger
    validating referenced BYOK key is `active` and `last_validated_at IS NOT NULL`)
  - `public.session_allowances` (included monthly session allowance per org/period)
  - `public.prepaid_session_packs` (prepaid session packs preserved across inactivity)
  - `public.conversation_sessions` (single active billable session per conversation,
    historical expired rows retained)
- New HMAC-authenticated account discovery RPC:
  - `billing_ledger._verify_account_discovery_token(...)`
  - `billing_ledger.list_credit_accounts(...)` (`aptlyst_app` and `aptlyst_billing`)

All new credit/account discovery operations preserve micro-credit `BigInteger` scale
(`1 Aptlyst Credit = 1,000,000 micro-credits`). Zero commercial allowances or prices
are seeded here.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a0b1c2d3e4f9"
down_revision: Union[str, None] = "f9a0b1c2d3e8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _revoke_all_from_known_roles(obj_sql: str, *, is_function: bool = False) -> None:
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


def _grant_execute(func_sig: str, roles: tuple[str, ...]) -> None:
    op.execute(f"ALTER FUNCTION {func_sig} OWNER TO aptlyst_migrator")
    _revoke_all_from_known_roles(func_sig, is_function=True)
    for role in roles:
        op.execute(f"GRANT EXECUTE ON FUNCTION {func_sig} TO {role}")


def _grant_internal(func_sig: str) -> None:
    op.execute(f"ALTER FUNCTION {func_sig} OWNER TO aptlyst_migrator")
    _revoke_all_from_known_roles(func_sig, is_function=True)


def upgrade() -> None:
    # 1. Additive composite identity unique constraints on existing parent tables
    op.create_unique_constraint(
        "uq_org_ai_provider_keys_identity",
        "organization_ai_provider_keys",
        ["id", "organization_id", "provider"],
    )
    op.create_unique_constraint(
        "uq_conversations_identity",
        "conversations",
        ["id", "organization_id", "chatbot_id"],
    )

    # 2. public.chatbot_provider_configs
    op.create_table(
        "chatbot_provider_configs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("chatbot_id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("billing_mode", sa.String(length=16), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model_name", sa.String(length=128), nullable=False),
        sa.Column("provider_key_id", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("chatbot_id", name="uq_chatbot_provider_cfg_chatbot_id"),
        sa.ForeignKeyConstraint(
            ["chatbot_id", "organization_id"],
            ["chatbots.id", "chatbots.organization_id"],
            ondelete="CASCADE",
            name="fk_chatbot_provider_cfg_chatbot_org",
        ),
        sa.ForeignKeyConstraint(
            ["provider_key_id", "organization_id", "provider"],
            [
                "organization_ai_provider_keys.id",
                "organization_ai_provider_keys.organization_id",
                "organization_ai_provider_keys.provider",
            ],
            ondelete="RESTRICT",
            name="fk_chatbot_provider_cfg_org_key",
        ),
        sa.CheckConstraint(
            "billing_mode IN ('managed', 'byok')",
            name="ck_chatbot_provider_cfg_billing_mode",
        ),
        sa.CheckConstraint(
            "provider IN ('openai', 'gemini', 'claude', 'groq', 'mock')",
            name="ck_chatbot_provider_cfg_provider",
        ),
        sa.CheckConstraint(
            "length(trim(model_name)) > 0",
            name="ck_chatbot_provider_cfg_model_non_empty",
        ),
        sa.CheckConstraint(
            "(billing_mode = 'byok' AND provider_key_id IS NOT NULL "
            "AND provider IN ('openai', 'gemini', 'claude')) "
            "OR (billing_mode = 'managed' AND provider_key_id IS NULL)",
            name="ck_chatbot_provider_cfg_mode_key_pairing",
        ),
    )
    op.create_index("ix_chatbot_provider_configs_organization_id", "chatbot_provider_configs", ["organization_id"])
    op.create_index("ix_chatbot_provider_configs_provider_key_id", "chatbot_provider_configs", ["provider_key_id"])

    # Trigger verifying any referenced BYOK key is active and validated at write time.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.validate_chatbot_provider_config_key()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_status       varchar(16);
            v_validated_at timestamptz;
        BEGIN
            IF NEW.billing_mode = 'byok' THEN
                SELECT k.status, k.last_validated_at
                  INTO v_status, v_validated_at
                  FROM public.organization_ai_provider_keys k
                 WHERE k.id              = NEW.provider_key_id
                   AND k.organization_id = NEW.organization_id
                   AND k.provider        = NEW.provider;

                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Referenced BYOK provider key not found for organization and provider';
                END IF;
                IF v_status <> 'active' THEN
                    RAISE EXCEPTION 'Referenced BYOK provider key must be active (got %)', v_status;
                END IF;
                IF v_validated_at IS NULL THEN
                    RAISE EXCEPTION 'Referenced BYOK provider key must be validated before assignment';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    _grant_internal("billing_ledger.validate_chatbot_provider_config_key()")
    op.execute(
        """
        CREATE TRIGGER trg_chatbot_provider_cfg_validate_key
        BEFORE INSERT OR UPDATE ON public.chatbot_provider_configs
        FOR EACH ROW
        EXECUTE FUNCTION billing_ledger.validate_chatbot_provider_config_key();
        """
    )

    # 3. public.session_allowances
    op.create_table(
        "session_allowances",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("billing_period_id", sa.UUID(), nullable=False),
        sa.Column("granted_sessions", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("consumed_sessions", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("status", sa.String(length=16), server_default="active", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["billing_period_id"], ["organization_billing_periods.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("organization_id", "billing_period_id", name="uq_session_allowances_org_period"),
        sa.UniqueConstraint("id", "organization_id", "billing_period_id", name="uq_session_allowances_identity"),
        sa.CheckConstraint("status IN ('active', 'expired')", name="ck_session_allowances_status"),
        sa.CheckConstraint(
            "granted_sessions >= 0 AND consumed_sessions >= 0",
            name="ck_session_allowances_non_negative",
        ),
        sa.CheckConstraint("consumed_sessions <= granted_sessions", name="ck_session_allowances_balance"),
    )
    op.create_index("ix_session_allowances_organization_id", "session_allowances", ["organization_id"])
    op.create_index("ix_session_allowances_billing_period_id", "session_allowances", ["billing_period_id"])

    # 4. public.prepaid_session_packs
    op.create_table(
        "prepaid_session_packs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("purchase_reference", sa.String(length=128), nullable=False),
        sa.Column("granted_sessions", sa.BigInteger(), nullable=False),
        sa.Column("consumed_sessions", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("status", sa.String(length=16), server_default="active", nullable=False),
        sa.Column("purchased_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("organization_id", "purchase_reference", name="uq_prepaid_session_packs_org_ref"),
        sa.UniqueConstraint("id", "organization_id", name="uq_prepaid_session_packs_identity"),
        sa.CheckConstraint("length(trim(purchase_reference)) > 0", name="ck_prepaid_session_packs_ref_non_empty"),
        sa.CheckConstraint("status IN ('active', 'exhausted', 'voided')", name="ck_prepaid_session_packs_status"),
        sa.CheckConstraint(
            "granted_sessions > 0 AND consumed_sessions >= 0",
            name="ck_prepaid_session_packs_non_negative",
        ),
        sa.CheckConstraint("consumed_sessions <= granted_sessions", name="ck_prepaid_session_packs_balance"),
    )
    op.create_index("ix_prepaid_session_packs_organization_id", "prepaid_session_packs", ["organization_id"])
    op.create_index(
        "ix_prepaid_session_packs_fifo",
        "prepaid_session_packs",
        ["organization_id", "status", "purchased_at", "id"],
    )

    # 5. public.conversation_sessions
    op.create_table(
        "conversation_sessions",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("chatbot_id", sa.UUID(), nullable=False),
        sa.Column("conversation_id", sa.UUID(), nullable=False),
        sa.Column("billing_period_id", sa.UUID(), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="active", nullable=False),
        sa.Column("allowance_source", sa.String(length=24), nullable=False),
        sa.Column("session_allowance_id", sa.UUID(), nullable=True),
        sa.Column("prepaid_pack_id", sa.UUID(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("last_visitor_activity_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["billing_period_id"], ["organization_billing_periods.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["conversation_id", "organization_id", "chatbot_id"],
            ["conversations.id", "conversations.organization_id", "conversations.chatbot_id"],
            ondelete="CASCADE",
            name="fk_conv_sessions_conversation_identity",
        ),
        sa.ForeignKeyConstraint(
            ["session_allowance_id", "organization_id", "billing_period_id"],
            ["session_allowances.id", "session_allowances.organization_id", "session_allowances.billing_period_id"],
            ondelete="RESTRICT",
            name="fk_conv_sessions_allowance_identity",
        ),
        sa.ForeignKeyConstraint(
            ["prepaid_pack_id", "organization_id"],
            ["prepaid_session_packs.id", "prepaid_session_packs.organization_id"],
            ondelete="RESTRICT",
            name="fk_conv_sessions_prepaid_pack_identity",
        ),
        sa.UniqueConstraint("organization_id", "idempotency_key", name="uq_conv_sessions_org_idempotency"),
        sa.CheckConstraint("status IN ('active', 'expired')", name="ck_conv_sessions_status"),
        sa.CheckConstraint(
            "allowance_source IN ('included_monthly', 'prepaid_pack')",
            name="ck_conv_sessions_allowance_source",
        ),
        sa.CheckConstraint(
            "(allowance_source = 'included_monthly' AND session_allowance_id IS NOT NULL "
            "AND prepaid_pack_id IS NULL) "
            "OR (allowance_source = 'prepaid_pack' AND prepaid_pack_id IS NOT NULL "
            "AND session_allowance_id IS NULL)",
            name="ck_conv_sessions_source_fk_pairing",
        ),
        sa.CheckConstraint(
            "expires_at = last_visitor_activity_at + interval '30 minutes'",
            name="ck_conv_sessions_window",
        ),
        sa.CheckConstraint("length(trim(idempotency_key)) > 0", name="ck_conv_sessions_idempotency_non_empty"),
    )
    op.create_index("ix_conversation_sessions_organization_id", "conversation_sessions", ["organization_id"])
    op.create_index("ix_conversation_sessions_chatbot_id", "conversation_sessions", ["chatbot_id"])
    op.create_index("ix_conversation_sessions_conversation_id", "conversation_sessions", ["conversation_id"])
    op.create_index("ix_conversation_sessions_billing_period_id", "conversation_sessions", ["billing_period_id"])
    op.create_index(
        "uq_conversation_sessions_single_active",
        "conversation_sessions",
        ["conversation_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_index(
        "ix_conv_sessions_org_period_status",
        "conversation_sessions",
        ["organization_id", "billing_period_id", "status"],
    )

    # 6. Enable default-deny RLS and revoke all direct access on every new table
    for tbl in (
        "public.chatbot_provider_configs",
        "public.session_allowances",
        "public.prepaid_session_packs",
        "public.conversation_sessions",
    ):
        op.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY")
        _revoke_all_from_known_roles(f"TABLE {tbl}")

    # 7. Credit-account discovery verifier and RPC (read audience, bounded limits)
    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger._verify_account_discovery_token(
            p_auth_token        text,
            p_organization_id   uuid,
            p_billing_period_id uuid,
            p_pool_type         varchar(32),
            p_limit             integer,
            p_offset            integer
        )
        RETURNS varchar(32)
        LANGUAGE plpgsql
        VOLATILE
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_key_id varchar(32);
            v_parts  text[];
        BEGIN
            IF p_limit IS NULL OR p_limit < 1 OR p_limit > 100 THEN
                RAISE EXCEPTION 'Invalid pagination limit for list_credit_accounts (must be 1..100)';
            END IF;
            IF p_offset IS NULL OR p_offset < 0 OR p_offset > 10000 THEN
                RAISE EXCEPTION 'Invalid pagination offset for list_credit_accounts (must be 0..10000)';
            END IF;

            SELECT t.key_id, t.parts
              INTO v_key_id, v_parts
              FROM billing_ledger._verify_token_envelope(
                  p_auth_token, 'aptlyst-billing-read', 'list_accounts', 11
              ) t;

            -- Matches the canonical 11-claim read envelope in f9a0b1c2d3e8:
            --   [5]=org_id, [6]=NULL (credit_account_id omitted for discovery),
            --   [7]=billing_period_id, [8]=pool_type (nullable),
            --   [9]=limit, [10]=offset, [11]=exp_epoch.
            PERFORM billing_ledger._assert_uuid_claim(v_parts[5], p_organization_id, false, 'organization_id');
            PERFORM billing_ledger._assert_uuid_claim(v_parts[6], NULL::uuid, true, 'credit_account_id');
            PERFORM billing_ledger._assert_uuid_claim(v_parts[7], p_billing_period_id, false, 'billing_period_id');
            PERFORM billing_ledger._assert_b64url_text_claim(v_parts[8], p_pool_type::text, true, 'pool_type');
            PERFORM billing_ledger._assert_bigint_claim(v_parts[9], p_limit::bigint, false, 'limit');
            PERFORM billing_ledger._assert_bigint_claim(v_parts[10], p_offset::bigint, false, 'offset');

            RETURN v_key_id;
        END;
        $$;
        """
    )
    _grant_internal(
        "billing_ledger._verify_account_discovery_token(text, uuid, uuid, varchar, integer, integer)"
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.list_credit_accounts(
            p_organization_id   uuid,
            p_billing_period_id uuid,
            p_pool_type         varchar(32),
            p_limit             integer,
            p_offset            integer,
            p_auth_token        text
        )
        RETURNS SETOF public.credit_accounts
        LANGUAGE plpgsql
        VOLATILE
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        BEGIN
            PERFORM billing_ledger._verify_account_discovery_token(
                p_auth_token,
                p_organization_id,
                p_billing_period_id,
                p_pool_type,
                p_limit,
                p_offset
            );

            RETURN QUERY
            SELECT a.*
              FROM public.credit_accounts a
             WHERE a.organization_id   = p_organization_id
               AND a.billing_period_id = p_billing_period_id
               AND (p_pool_type IS NULL OR a.pool_type = p_pool_type)
             ORDER BY a.created_at ASC, a.id ASC
             LIMIT p_limit OFFSET p_offset;
        END;
        $$;
        """
    )
    _grant_execute(
        "billing_ledger.list_credit_accounts(uuid, uuid, varchar, integer, integer, text)",
        ("aptlyst_app", "aptlyst_billing"),
    )


def downgrade() -> None:
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger.list_credit_accounts("
        "uuid, uuid, varchar, integer, integer, text)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger._verify_account_discovery_token("
        "text, uuid, uuid, varchar, integer, integer)"
    )

    op.drop_table("conversation_sessions")
    op.drop_table("prepaid_session_packs")
    op.drop_table("session_allowances")

    op.execute("DROP TRIGGER IF EXISTS trg_chatbot_provider_cfg_validate_key ON public.chatbot_provider_configs")
    op.drop_table("chatbot_provider_configs")
    op.execute("DROP FUNCTION IF EXISTS billing_ledger.validate_chatbot_provider_config_key()")

    op.drop_constraint("uq_conversations_identity", "conversations", type_="unique")
    op.drop_constraint("uq_org_ai_provider_keys_identity", "organization_ai_provider_keys", type_="unique")
