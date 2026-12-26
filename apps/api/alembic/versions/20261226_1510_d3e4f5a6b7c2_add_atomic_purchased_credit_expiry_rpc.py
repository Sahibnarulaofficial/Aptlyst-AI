"""Add atomic subscription-aware purchased-credit expiry RPC (Stage F.5.5.4B).

Revision ID: d3e4f5a6b7c2
Revises: c2d3e4f5a6b1
Create Date: 2026-12-26 15:10:00.000000+00:00

Additive only — zero table/column changes, zero edits to existing RPCs:
- Adds `billing_ledger.expire_inactive_purchased_account(...)` owned by
  `aptlyst_migrator`, `SECURITY DEFINER`, `SET search_path = ''`, executable
  ONLY by `aptlyst_billing`.
- Serializes expiry directly against `apply_subscription_reactivated` on the
  same `public.subscriptions` `FOR UPDATE` row lock, verifies the 10-day
  inactivity deadline using `pg_catalog.clock_timestamp()`, and delegates
  all ledger/account transitions directly to `billing_ledger.expire_credit_account`.
"""

from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "d3e4f5a6b7c2"
down_revision: Union[str, None] = "c2d3e4f5a6b1"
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

            -- 1. Verify HMAC admin token first (fail closed before locking rows)
            PERFORM billing_ledger._verify_admin_token(
                p_auth_token, 'expiry',
                p_organization_id, p_credit_account_id, p_billing_period_id,
                'purchased', NULL, p_idempotency_key,
                NULL, NULL, p_actor_user_id
            );

            -- 2. Serialize directly against apply_subscription_reactivated on the same subscriptions row
            SELECT *
              INTO v_sub
              FROM public.subscriptions s
             WHERE s.id = p_subscription_id
               AND s.organization_id = p_organization_id
               FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'subscription_not_found_for_organization';
            END IF;

            -- 3. Enforce approved 10-day inactivity deadline using authoritative DB clock_timestamp()
            IF v_sub.status::text NOT IN ('canceled', 'unpaid', 'incomplete_expired')
               OR v_sub.inactive_since IS NULL THEN
                RAISE EXCEPTION 'subscription_not_inactive';
            END IF;

            IF pg_catalog.clock_timestamp() < (v_sub.inactive_since + INTERVAL '10 days') THEN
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
    op.execute(f"DROP FUNCTION IF EXISTS {_FUNC_SIG}")
