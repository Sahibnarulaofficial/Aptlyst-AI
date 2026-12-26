"""Add append-only prepaid session-pack purchase events and atomic grant RPC (Stage F.5.5.4C).

Revision ID: f5a6b7c8d9e4
Revises: e4f5a6b7c8d3
Create Date: 2026-12-26 19:40:00.000000+00:00

Additive only — zero edits to existing tables, RPCs, or credit-ledger expiry rules:
- Creates append-only `public.prepaid_session_pack_events` with RLS enabled,
  zero permissive policies for runtime/public roles, and `UPDATE`/`DELETE`
  blocked by `billing_ledger.prevent_append_only_mutation()`.
- Grants least-privilege `SELECT, INSERT` on `public.prepaid_session_packs` and
  `public.prepaid_session_pack_events` to `aptlyst_migrator` ONLY, with scoped
  RLS policies (exact same pattern as `f9a0b1c2d3e8` and `e4f5a6b7c8d3`).
- Adds `billing_ledger.grant_prepaid_session_pack(...)` owned by `aptlyst_migrator`,
  `SECURITY DEFINER`, `SET search_path = ''`, executable ONLY by `aptlyst_billing`.
- Reuses `billing_ledger._verify_token_envelope` with audience
  `aptlyst-billing-admin` and operation `session_pack_grant`, binding
  organization, subscription, billing period, pool (`prepaid_session_pack`),
  session quantity, idempotency key, purchase reference SHA-256, and actor UUID.
- Enforces deadlock-free org-scoped advisory lock, exact idempotent replay,
  conflict rejection, and zero expiry policy for prepaid session packs.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "f5a6b7c8d9e4"
down_revision: Union[str, None] = "e4f5a6b7c8d3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE_NAME = "prepaid_session_pack_events"
_FUNC_SIG = (
    "billing_ledger.grant_prepaid_session_pack("
    "uuid, uuid, uuid, bigint, varchar, varchar, uuid, text)"
)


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


def _revoke_function_from_known_roles(func_sig: str) -> None:
    op.execute(f"REVOKE ALL ON FUNCTION {func_sig} FROM PUBLIC")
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
                    EXECUTE format('REVOKE ALL ON FUNCTION {func_sig} FROM %I', r);
                END IF;
            END LOOP;
        END;
        $$;
        """
    )


def upgrade() -> None:
    # 1. Create append-only purchase provenance table
    op.create_table(
        _TABLE_NAME,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("pack_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "subscription_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("subscriptions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "billing_period_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organization_billing_periods.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "event_type",
            sa.String(length=32),
            nullable=False,
            server_default="purchase_granted",
        ),
        sa.Column("granted_sessions", sa.BigInteger(), nullable=False),
        sa.Column("purchase_reference", sa.String(length=128), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("actor_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("auth_key_id", sa.String(length=32), nullable=False),
        sa.Column("actor_role", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.ForeignKeyConstraint(
            ["pack_id", "organization_id"],
            ["prepaid_session_packs.id", "prepaid_session_packs.organization_id"],
            ondelete="RESTRICT",
            name="fk_prepaid_pack_events_pack_identity",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_prepaid_pack_events_org_idem",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "purchase_reference",
            name="uq_prepaid_pack_events_org_ref",
        ),
        sa.CheckConstraint(
            "event_type IN ('purchase_granted')",
            name="ck_prepaid_pack_events_type",
        ),
        sa.CheckConstraint(
            "granted_sessions > 0",
            name="ck_prepaid_pack_events_positive_qty",
        ),
        sa.CheckConstraint(
            "length(trim(purchase_reference)) > 0",
            name="ck_prepaid_pack_events_ref_non_empty",
        ),
        sa.CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_prepaid_pack_events_idem_non_empty",
        ),
    )
    op.create_index(
        "ix_prepaid_session_pack_events_organization_id",
        _TABLE_NAME,
        ["organization_id"],
    )
    op.create_index(
        "ix_prepaid_session_pack_events_pack_id",
        _TABLE_NAME,
        ["pack_id"],
    )
    op.create_index(
        "ix_prepaid_session_pack_events_subscription_id",
        _TABLE_NAME,
        ["subscription_id"],
    )
    op.create_index(
        "ix_prepaid_session_pack_events_billing_period_id",
        _TABLE_NAME,
        ["billing_period_id"],
    )

    op.execute(f"ALTER TABLE public.{_TABLE_NAME} OWNER TO aptlyst_migrator")
    op.execute(f"ALTER TABLE public.{_TABLE_NAME} ENABLE ROW LEVEL SECURITY")
    _revoke_table_from_known_roles(_TABLE_NAME)

    # 2. Enforce append-only immutability (UPDATE / DELETE blocked)
    op.execute(
        f"""
        CREATE TRIGGER trg_prepaid_pack_events_append_only
            BEFORE UPDATE OR DELETE ON public.{_TABLE_NAME}
            FOR EACH ROW
            EXECUTE FUNCTION billing_ledger.prevent_append_only_mutation();
        """
    )

    # 3. Least-privilege grants & scoped RLS policies for aptlyst_migrator only
    op.execute(
        "GRANT SELECT (id, organization_id, purchase_reference, granted_sessions, "
        "consumed_sessions, status, purchased_at), "
        "INSERT (id, organization_id, purchase_reference, granted_sessions, "
        "consumed_sessions, status, purchased_at, created_at, updated_at) "
        "ON public.prepaid_session_packs TO aptlyst_migrator"
    )
    op.execute(
        """
        CREATE POLICY aptlyst_migrator_select_prepaid_packs
            ON public.prepaid_session_packs
            FOR SELECT
            TO aptlyst_migrator
            USING (true);
        """
    )
    op.execute(
        """
        CREATE POLICY aptlyst_migrator_insert_prepaid_packs
            ON public.prepaid_session_packs
            FOR INSERT
            TO aptlyst_migrator
            WITH CHECK (true);
        """
    )
    op.execute(
        f"""
        CREATE POLICY aptlyst_migrator_select_prepaid_pack_events
            ON public.{_TABLE_NAME}
            FOR SELECT
            TO aptlyst_migrator
            USING (true);
        """
    )
    op.execute(
        f"""
        CREATE POLICY aptlyst_migrator_insert_prepaid_pack_events
            ON public.{_TABLE_NAME}
            FOR INSERT
            TO aptlyst_migrator
            WITH CHECK (true);
        """
    )

    # 4. Atomic SECURITY DEFINER grant RPC (aptlyst_billing only)
    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.grant_prepaid_session_pack(
            p_organization_id    uuid,
            p_subscription_id    uuid,
            p_billing_period_id  uuid,
            p_granted_sessions   bigint,
            p_purchase_reference varchar(128),
            p_idempotency_key    varchar(128),
            p_actor_user_id      uuid,
            p_auth_token         text
        )
        RETURNS public.prepaid_session_pack_events
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_key_id       varchar(32);
            v_parts        text[];
            v_expected_ref text;
            v_clean_ref    text;
            v_clean_idem   text;
            v_sub_status   text;
            v_bp_id        uuid;
            v_pack_id      uuid;
            v_existing_ev  public.prepaid_session_pack_events%ROWTYPE;
            v_inserted_ev  public.prepaid_session_pack_events%ROWTYPE;
            v_now          timestamptz;
        BEGIN
            IF p_organization_id IS NULL OR p_subscription_id IS NULL
               OR p_billing_period_id IS NULL OR p_actor_user_id IS NULL THEN
                RAISE EXCEPTION 'Required UUID arguments must not be null';
            END IF;

            IF p_granted_sessions IS NULL OR p_granted_sessions <= 0 THEN
                RAISE EXCEPTION 'granted_sessions must be a positive integer';
            END IF;

            v_clean_ref := pg_catalog.btrim(p_purchase_reference);
            v_clean_idem := pg_catalog.btrim(p_idempotency_key);
            IF v_clean_ref IS NULL OR pg_catalog.length(v_clean_ref) = 0 THEN
                RAISE EXCEPTION 'purchase_reference must be non-empty';
            END IF;
            IF v_clean_idem IS NULL OR pg_catalog.length(v_clean_idem) = 0 THEN
                RAISE EXCEPTION 'idempotency_key must be non-empty';
            END IF;

            -- 1. Verify HMAC admin token envelope FIRST (fail closed before locking)
            SELECT t.key_id, t.parts
              INTO v_key_id, v_parts
              FROM billing_ledger._verify_token_envelope(
                  p_auth_token, 'aptlyst-billing-admin', 'session_pack_grant', 14
              ) t;

            PERFORM billing_ledger._assert_uuid_claim(v_parts[5], p_organization_id, false, 'organization_id');
            PERFORM billing_ledger._assert_uuid_claim(v_parts[6], p_subscription_id, false, 'subscription_id');
            PERFORM billing_ledger._assert_uuid_claim(v_parts[7], p_billing_period_id, false, 'billing_period_id');
            PERFORM billing_ledger._assert_b64url_text_claim(v_parts[8], 'prepaid_session_pack', false, 'pool_type');
            PERFORM billing_ledger._assert_bigint_claim(v_parts[9], p_granted_sessions, false, 'granted_sessions');
            PERFORM billing_ledger._assert_b64url_text_claim(v_parts[10], v_clean_idem, false, 'idempotency_key');

            IF v_parts[12] IS DISTINCT FROM '-' THEN
                RAISE EXCEPTION 'Auth claim mismatch for reverses_entry_id';
            END IF;

            IF v_parts[13] IS NULL OR v_parts[13] !~ '^[0-9a-f]{64}$' THEN
                RAISE EXCEPTION 'Invalid purchase_reference_sha256 claim format';
            END IF;
            v_expected_ref := billing_ledger._sha256_hex(v_clean_ref);
            IF v_parts[13] IS DISTINCT FROM v_expected_ref THEN
                RAISE EXCEPTION 'Auth claim mismatch for purchase_reference_sha256';
            END IF;

            PERFORM billing_ledger._assert_uuid_claim(v_parts[14], p_actor_user_id, false, 'actor_user_id');

            -- 2. Org-level transaction-scoped advisory lock (deadlock-free serialization)
            PERFORM pg_catalog.pg_advisory_xact_lock(
                pg_catalog.hashtextextended(
                    p_organization_id::text || pg_catalog.chr(58) || 'prepaid_session_pack', 0
                )
            );

            -- 3. Idempotent replay check on append-only events table
            SELECT *
              INTO v_existing_ev
              FROM public.prepaid_session_pack_events e
             WHERE e.organization_id = p_organization_id
               AND e.idempotency_key = v_clean_idem;
            IF FOUND THEN
                IF v_existing_ev.purchase_reference IS DISTINCT FROM v_clean_ref
                   OR v_existing_ev.granted_sessions IS DISTINCT FROM p_granted_sessions
                   OR v_existing_ev.subscription_id IS DISTINCT FROM p_subscription_id
                   OR v_existing_ev.billing_period_id IS DISTINCT FROM p_billing_period_id THEN
                    RAISE EXCEPTION 'idempotency_conflict_prepaid_session_pack';
                END IF;
                RETURN v_existing_ev;
            END IF;

            -- 4. Reject reuse of an existing purchase_reference with a different idempotency_key
            IF EXISTS (
                SELECT 1
                  FROM public.prepaid_session_packs p
                 WHERE p.organization_id = p_organization_id
                   AND p.purchase_reference = v_clean_ref
            ) THEN
                RAISE EXCEPTION 'idempotency_conflict_prepaid_session_pack';
            END IF;

            -- 5. Lock and verify subscription eligibility (no inactive grants)
            SELECT s.status::text
              INTO v_sub_status
              FROM public.subscriptions s
             WHERE s.id = p_subscription_id
               AND s.organization_id = p_organization_id
               FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'subscription_not_found_for_organization';
            END IF;
            IF v_sub_status NOT IN ('active', 'past_due') THEN
                RAISE EXCEPTION 'subscription_not_eligible_for_session_pack';
            END IF;

            -- 6. Lock and verify billing period ownership
            SELECT bp.id
              INTO v_bp_id
              FROM public.organization_billing_periods bp
             WHERE bp.id = p_billing_period_id
               AND bp.organization_id = p_organization_id
               FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'billing_period_not_found_for_organization';
            END IF;

            -- 7. Atomically create pack and append-only provenance event (no expiry)
            v_now := pg_catalog.clock_timestamp();
            v_pack_id := pg_catalog.gen_random_uuid();

            INSERT INTO public.prepaid_session_packs (
                id, organization_id, purchase_reference, granted_sessions,
                consumed_sessions, status, purchased_at, created_at, updated_at
            ) VALUES (
                v_pack_id, p_organization_id, v_clean_ref, p_granted_sessions,
                0, 'active', v_now, v_now, v_now
            );

            INSERT INTO public.prepaid_session_pack_events (
                id, organization_id, pack_id, subscription_id, billing_period_id,
                event_type, granted_sessions, purchase_reference, idempotency_key,
                actor_user_id, auth_key_id, actor_role, created_at
            ) VALUES (
                pg_catalog.gen_random_uuid(), p_organization_id, v_pack_id,
                p_subscription_id, p_billing_period_id, 'purchase_granted',
                p_granted_sessions, v_clean_ref, v_clean_idem,
                p_actor_user_id, v_key_id, session_user, v_now
            )
            RETURNING * INTO v_inserted_ev;

            RETURN v_inserted_ev;
        END;
        $$;
        """
    )

    op.execute(f"ALTER FUNCTION {_FUNC_SIG} OWNER TO aptlyst_migrator")
    _revoke_function_from_known_roles(_FUNC_SIG)
    op.execute(f"GRANT EXECUTE ON FUNCTION {_FUNC_SIG} TO aptlyst_billing")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION IF EXISTS {_FUNC_SIG}")
    op.execute(
        f"DROP POLICY IF EXISTS aptlyst_migrator_insert_prepaid_pack_events "
        f"ON public.{_TABLE_NAME}"
    )
    op.execute(
        f"DROP POLICY IF EXISTS aptlyst_migrator_select_prepaid_pack_events "
        f"ON public.{_TABLE_NAME}"
    )
    op.execute(
        "DROP POLICY IF EXISTS aptlyst_migrator_insert_prepaid_packs "
        "ON public.prepaid_session_packs"
    )
    op.execute(
        "DROP POLICY IF EXISTS aptlyst_migrator_select_prepaid_packs "
        "ON public.prepaid_session_packs"
    )
    op.execute(
        "REVOKE SELECT (id, organization_id, purchase_reference, granted_sessions, "
        "consumed_sessions, status, purchased_at), "
        "INSERT (id, organization_id, purchase_reference, granted_sessions, "
        "consumed_sessions, status, purchased_at, created_at, updated_at) "
        "ON public.prepaid_session_packs FROM aptlyst_migrator"
    )
    op.execute(f"DROP TRIGGER IF EXISTS trg_prepaid_pack_events_append_only ON public.{_TABLE_NAME}")
    op.drop_index("ix_prepaid_session_pack_events_billing_period_id", table_name=_TABLE_NAME)
    op.drop_index("ix_prepaid_session_pack_events_subscription_id", table_name=_TABLE_NAME)
    op.drop_index("ix_prepaid_session_pack_events_pack_id", table_name=_TABLE_NAME)
    op.drop_index("ix_prepaid_session_pack_events_organization_id", table_name=_TABLE_NAME)
    op.drop_table(_TABLE_NAME)
