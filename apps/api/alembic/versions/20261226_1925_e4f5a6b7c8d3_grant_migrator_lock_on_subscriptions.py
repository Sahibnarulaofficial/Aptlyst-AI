"""Grant least-privilege SELECT/FOR UPDATE on public.subscriptions to aptlyst_migrator.

Revision ID: e4f5a6b7c8d3
Revises: d3e4f5a6b7c2
Create Date: 2026-12-26 19:25:00.000000+00:00

Fixes the InsufficientPrivilege defect uncovered by direct PostgreSQL 16
verification of `billing_ledger.expire_inactive_purchased_account(...)`:
- Follows the exact least-privilege precedent established in `f9a0b1c2d3e8`
  for `public.organization_billing_periods`.
- Narrows the RPC's subscription query from `SELECT *` to the four columns
  actually required (`id, status, inactive_since` with `WHERE organization_id`).
- Grants column-level `SELECT (id, organization_id, status, inactive_since),
  UPDATE (id)` on `public.subscriptions` to `aptlyst_migrator` only.
- Adds strictly scoped RLS policies on `public.subscriptions` for
  `aptlyst_migrator` (column-level grants still deny all other columns).
- Preserves SECURITY DEFINER, owner `aptlyst_migrator`, `SET search_path = ''`,
  and `EXECUTE` granted exclusively to `aptlyst_billing`.
"""

from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "e4f5a6b7c8d3"
down_revision: Union[str, None] = "d3e4f5a6b7c2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_FUNC_SIG = (
    "billing_ledger.expire_inactive_purchased_account("
    "uuid, uuid, uuid, uuid, varchar, uuid, text)"
)


def _revoke_all_from_known_roles(func_sig: str) -> None:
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
    # 1. Least-privilege column grants for aptlyst_migrator to read status/inactive_since
    #    and acquire FOR UPDATE row locks on public.subscriptions without accessing other columns.
    op.execute(
        "GRANT SELECT (id, organization_id, status, inactive_since), UPDATE (id) "
        "ON public.subscriptions TO aptlyst_migrator"
    )
    # 2. public.subscriptions has RLS enabled. Grant aptlyst_migrator strictly scoped
    #    SELECT/UPDATE policies so the SECURITY DEFINER RPC can lock/verify the row.
    op.execute(
        """
        CREATE POLICY aptlyst_migrator_select_subscriptions
            ON public.subscriptions
            FOR SELECT
            TO aptlyst_migrator
            USING (true);
        """
    )
    op.execute(
        """
        CREATE POLICY aptlyst_migrator_lock_subscriptions
            ON public.subscriptions
            FOR UPDATE
            TO aptlyst_migrator
            USING (true)
            WITH CHECK (true);
        """
    )

    # 3. Narrow SELECT * -> SELECT s.id, s.status, s.inactive_since to match column-level GRANT.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.expire_inactive_purchased_account(
            p_organization_id   uuid,
            p_subscription_id   uuid,
            p_credit_account_id uuid,
            p_billing_period_id uuid,
            p_idempotency_key   varchar(128),
            p_actor_user_id     uuid,
            p_auth_token        text
        )
        RETURNS public.credit_account_lifecycle_events
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_sub_id         uuid;
            v_sub_status     text;
            v_inactive_since timestamptz;
        BEGIN
            IF p_subscription_id IS NULL THEN
                RAISE EXCEPTION 'p_subscription_id is required';
            END IF;

            -- 1. Verify HMAC admin token first (fail closed before locking rows)
            PERFORM billing_ledger._verify_admin_token(
                p_auth_token, 'expiry',
                p_organization_id, p_credit_account_id, p_billing_period_id,
                'purchased', NULL, p_idempotency_key,
                NULL, NULL, p_actor_user_id
            );

            -- 2. Serialize directly against apply_subscription_reactivated on the same subscriptions row
            SELECT s.id, s.status::text, s.inactive_since
              INTO v_sub_id, v_sub_status, v_inactive_since
              FROM public.subscriptions s
             WHERE s.id = p_subscription_id
               AND s.organization_id = p_organization_id
               FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'subscription_not_found_for_organization';
            END IF;

            -- 3. Enforce approved 10-day inactivity deadline using authoritative DB clock_timestamp()
            IF v_sub_status NOT IN ('canceled', 'unpaid', 'incomplete_expired')
               OR v_inactive_since IS NULL THEN
                RAISE EXCEPTION 'subscription_not_inactive';
            END IF;

            IF pg_catalog.clock_timestamp() < (v_inactive_since + INTERVAL '10 days') THEN
                RAISE EXCEPTION 'purchased_credit_expiry_not_due';
            END IF;

            -- 4. Delegate directly to existing expire_credit_account (zero duplicated accounting logic)
            RETURN billing_ledger.expire_credit_account(
                p_organization_id,
                p_credit_account_id,
                p_billing_period_id,
                'purchased',
                p_idempotency_key,
                p_actor_user_id,
                p_auth_token
            );
        END;
        $$;
        """
    )

    op.execute(f"ALTER FUNCTION {_FUNC_SIG} OWNER TO aptlyst_migrator")
    _revoke_all_from_known_roles(_FUNC_SIG)
    op.execute(f"GRANT EXECUTE ON FUNCTION {_FUNC_SIG} TO aptlyst_billing")


def downgrade() -> None:
    # Restore previous d3e4f5a6b7c2 function body and revoke grants/policies added here.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.expire_inactive_purchased_account(
            p_organization_id   uuid,
            p_subscription_id   uuid,
            p_credit_account_id uuid,
            p_billing_period_id uuid,
            p_idempotency_key   varchar(128),
            p_actor_user_id     uuid,
            p_auth_token        text
        )
        RETURNS public.credit_account_lifecycle_events
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_sub public.subscriptions%ROWTYPE;
        BEGIN
            IF p_subscription_id IS NULL THEN
                RAISE EXCEPTION 'p_subscription_id is required';
            END IF;

            PERFORM billing_ledger._verify_admin_token(
                p_auth_token, 'expiry',
                p_organization_id, p_credit_account_id, p_billing_period_id,
                'purchased', NULL, p_idempotency_key,
                NULL, NULL, p_actor_user_id
            );

            SELECT *
              INTO v_sub
              FROM public.subscriptions s
             WHERE s.id = p_subscription_id
               AND s.organization_id = p_organization_id
               FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'subscription_not_found_for_organization';
            END IF;

            IF v_sub.status::text NOT IN ('canceled', 'unpaid', 'incomplete_expired')
               OR v_sub.inactive_since IS NULL THEN
                RAISE EXCEPTION 'subscription_not_inactive';
            END IF;

            IF pg_catalog.clock_timestamp() < (v_sub.inactive_since + INTERVAL '10 days') THEN
                RAISE EXCEPTION 'purchased_credit_expiry_not_due';
            END IF;

            RETURN billing_ledger.expire_credit_account(
                p_organization_id,
                p_credit_account_id,
                p_billing_period_id,
                'purchased',
                p_idempotency_key,
                p_actor_user_id,
                p_auth_token
            );
        END;
        $$;
        """
    )
    op.execute(f"ALTER FUNCTION {_FUNC_SIG} OWNER TO aptlyst_migrator")
    _revoke_all_from_known_roles(_FUNC_SIG)
    op.execute(f"GRANT EXECUTE ON FUNCTION {_FUNC_SIG} TO aptlyst_billing")

    op.execute(
        "DROP POLICY IF EXISTS aptlyst_migrator_lock_subscriptions "
        "ON public.subscriptions"
    )
    op.execute(
        "DROP POLICY IF EXISTS aptlyst_migrator_select_subscriptions "
        "ON public.subscriptions"
    )
    op.execute(
        "REVOKE SELECT (id, organization_id, status, inactive_since), UPDATE (id) "
        "ON public.subscriptions FROM aptlyst_migrator"
    )
