"""Add credit ledger RPCs, HMAC verifier, and atomic triggers (Stage 3C.1.2C.2).

Revision ID: f9a0b1c2d3e8
Revises: e8f9a0b1c2d7
Create Date: 2026-12-25 16:20:00.000000+00:00

Implements Stage 3C.1.2C.2 (additive migration only; foundation e8f9a0b1c2d7 untouched):
- Dynamic resolution (or creation if absent) of `pgcrypto` extension without
  relocating an existing shared installation; never dropped on downgrade.
- `billing_ledger.hmac_keys` table with 3 independent audience namespaces
  (`aptlyst-billing-runtime`, `aptlyst-billing-admin`, `aptlyst-billing-read`),
  RLS enabled with zero permissive policies, NO direct privileges for runtime,
  billing, PUBLIC, anon, authenticated, or service_role, and zero seeded secrets.
- Strict canonical token parsing and HMAC-SHA256 verification helpers (fixed-length
  XOR byte comparison without early exit; PL/pgSQL cannot guarantee hardware-level
  constant-time execution).
- `BEFORE INSERT` ledger validation trigger and `AFTER INSERT` atomic counter
  application trigger on `public.credit_ledger_entries`.
- All 11 approved SECURITY DEFINER RPCs owned by `aptlyst_migrator` with
  `SET search_path = ''`, explicit object qualification, canonical lock order
  (`0A -> 0B -> 1 -> 2 -> 3A -> 3B`), and least-privilege `GRANT EXECUTE`:
  - Runtime (`aptlyst_app` only):
    1. `billing_ledger.reserve_credits`
    2. `billing_ledger.consume_credits`
    3. `billing_ledger.release_credits`
    4. `billing_ledger.record_overrun`
  - Billing admin (`aptlyst_billing` only):
    5. `billing_ledger.provision_credit_account`
    6. `billing_ledger.grant_trial_credits`
    7. `billing_ledger.grant_renewal_credits`
    8. `billing_ledger.expire_credit_account`
    9. `billing_ledger.reverse_ledger_entry`
  - Read (`aptlyst_app` and `aptlyst_billing`):
    10. `billing_ledger.list_credit_ledger_entries`
    11. `billing_ledger.list_credit_lifecycle_events`

Explicitly deferred (NOT in this migration):
- Python HMAC signer/client (C.3).
- Runtime/public-chat integration (C.1.2D).
- Trial credit grant amount, conversion rate, and overrun threshold policies.
- Provider changes (Groq remains active; Gemini remains unauthorized).
"""

from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "f9a0b1c2d3e8"
down_revision: Union[str, None] = "e8f9a0b1c2d7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _revoke_all_from_known_roles(obj_sql: str, *, is_function: bool = False) -> None:
    """Safely REVOKE ALL from PUBLIC and any optional Supabase/custom roles that exist."""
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
                    EXECUTE pg_catalog.format('{prefix} {obj_sql} FROM %I', r);
                END IF;
            END LOOP;
        END;
        $$;
        """
    )


def _grant_execute(fn_sig: str, roles: Sequence[str]) -> None:
    """Transfer ownership to aptlyst_migrator, revoke all, and grant EXECUTE to listed roles."""
    op.execute(f"ALTER FUNCTION {fn_sig} OWNER TO aptlyst_migrator")
    _revoke_all_from_known_roles(fn_sig, is_function=True)
    for role in roles:
        op.execute(f"GRANT EXECUTE ON FUNCTION {fn_sig} TO {role}")


def _grant_internal(fn_sig: str) -> None:
    """Transfer ownership to aptlyst_migrator and revoke all EXECUTE privileges."""
    op.execute(f"ALTER FUNCTION {fn_sig} OWNER TO aptlyst_migrator")
    _revoke_all_from_known_roles(fn_sig, is_function=True)


def upgrade() -> None:
    # ------------------------------------------------------------------
    # 1. Verify prerequisite roles and schema from e8f9a0b1c2d7 exist
    # ------------------------------------------------------------------
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'aptlyst_migrator')
               OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'aptlyst_app')
               OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'aptlyst_billing') THEN
                RAISE EXCEPTION 'Required roles from e8f9a0b1c2d7 are missing';
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = 'billing_ledger') THEN
                RAISE EXCEPTION 'Required schema billing_ledger from e8f9a0b1c2d7 is missing';
            END IF;
        END;
        $$;
        """
    )

    # ------------------------------------------------------------------
    # 2. Create billing_ledger.hmac_keys (default-deny RLS, zero secrets)
    # ------------------------------------------------------------------
    op.execute(
        """
        CREATE TABLE billing_ledger.hmac_keys (
            key_id       varchar(32) NOT NULL PRIMARY KEY,
            audience     varchar(40) NOT NULL,
            secret_bytes bytea       NOT NULL,
            status       varchar(16) NOT NULL,
            not_before   timestamptz NOT NULL,
            expires_at   timestamptz NULL,
            revoked_at   timestamptz NULL,
            created_at   timestamptz NOT NULL DEFAULT pg_catalog.now(),
            CONSTRAINT ck_hmac_keys_key_id_format CHECK (key_id ~ '^[A-Za-z0-9_-]{1,32}$'),
            CONSTRAINT ck_hmac_keys_audience CHECK (
                audience IN (
                    'aptlyst-billing-runtime',
                    'aptlyst-billing-admin',
                    'aptlyst-billing-read'
                )
            ),
            CONSTRAINT ck_hmac_keys_secret_min_length CHECK (pg_catalog.octet_length(secret_bytes) >= 32),
            CONSTRAINT ck_hmac_keys_status CHECK (status IN ('active', 'rotating', 'revoked')),
            CONSTRAINT ck_hmac_keys_window CHECK (expires_at IS NULL OR expires_at > not_before),
            CONSTRAINT ck_hmac_keys_revoked_consistency CHECK (
                (status = 'revoked' AND revoked_at IS NOT NULL)
                OR (status <> 'revoked' AND revoked_at IS NULL)
            )
        );
        """
    )
    op.execute(
        "CREATE INDEX ix_hmac_keys_audience_status ON billing_ledger.hmac_keys (audience, status)"
    )
    op.execute("ALTER TABLE billing_ledger.hmac_keys OWNER TO aptlyst_migrator")
    op.execute("ALTER TABLE billing_ledger.hmac_keys ENABLE ROW LEVEL SECURITY")
    _revoke_all_from_known_roles("billing_ledger.hmac_keys")
    # Grant schema USAGE so aptlyst_app/aptlyst_billing can resolve RPC names for
    # which they hold explicit EXECUTE. Schema USAGE grants zero table/key access.
    op.execute("GRANT USAGE ON SCHEMA billing_ledger TO aptlyst_app")
    op.execute("GRANT USAGE ON SCHEMA billing_ledger TO aptlyst_billing")
    # Least-privilege grant so SECURITY DEFINER RPCs owned by aptlyst_migrator can
    # acquire Level 1 FOR UPDATE row locks and validate organization ownership on
    # public.organization_billing_periods without modifying business columns.
    op.execute(
        "GRANT SELECT (id, organization_id), UPDATE (id) "
        "ON public.organization_billing_periods TO aptlyst_migrator"
    )
    # public.organization_billing_periods has RLS enabled. Grant aptlyst_migrator
    # strictly scoped SELECT/UPDATE policies so SECURITY DEFINER RPCs can acquire
    # Level 1 FOR UPDATE locks (column-level GRANT still blocks all business columns).
    op.execute(
        """
        CREATE POLICY aptlyst_migrator_select_billing_periods
            ON public.organization_billing_periods
            FOR SELECT
            TO aptlyst_migrator
            USING (true);
        """
    )
    op.execute(
        """
        CREATE POLICY aptlyst_migrator_lock_billing_periods
            ON public.organization_billing_periods
            FOR UPDATE
            TO aptlyst_migrator
            USING (true)
            WITH CHECK (true);
        """
    )

    # ------------------------------------------------------------------
    # 3. Resolve pgcrypto without relocating an existing installation,
    #    and create crypto helper functions bound to its exact schema.
    # ------------------------------------------------------------------
    op.execute(
        """
        DO $$
        DECLARE
            v_ext_schema text;
        BEGIN
            SELECT n.nspname
              INTO v_ext_schema
              FROM pg_catalog.pg_extension e
              JOIN pg_catalog.pg_namespace n ON n.oid = e.extnamespace
             WHERE e.extname = 'pgcrypto';

            IF NOT FOUND THEN
                CREATE SCHEMA IF NOT EXISTS extensions;
                CREATE EXTENSION pgcrypto WITH SCHEMA extensions;
                v_ext_schema := 'extensions';
            END IF;

            IF v_ext_schema IS NULL
               OR v_ext_schema !~ '^[a-z_][a-z0-9_]*$'
               OR v_ext_schema ~ '^pg_' THEN
                RAISE EXCEPTION 'Unsafe or unresolvable pgcrypto schema: %', v_ext_schema;
            END IF;

            -- Only aptlyst_migrator (SECURITY DEFINER owner) needs USAGE on the pgcrypto schema.
            EXECUTE pg_catalog.format('GRANT USAGE ON SCHEMA %I TO aptlyst_migrator', v_ext_schema);

            EXECUTE pg_catalog.format(
                $fn$
                CREATE OR REPLACE FUNCTION billing_ledger._sha256_hex(p_input text)
                RETURNS text
                LANGUAGE sql
                IMMUTABLE
                SECURITY DEFINER
                SET search_path = ''
                AS $body$
                    SELECT pg_catalog.encode(
                        %I.digest(pg_catalog.convert_to(p_input, 'UTF8'), 'sha256'),
                        'hex'
                    );
                $body$;
                $fn$,
                v_ext_schema
            );

            EXECUTE pg_catalog.format(
                $fn$
                CREATE OR REPLACE FUNCTION billing_ledger._hmac_sha256_bytes(
                    p_payload bytea,
                    p_secret bytea
                )
                RETURNS bytea
                LANGUAGE sql
                IMMUTABLE
                SECURITY DEFINER
                SET search_path = ''
                AS $body$
                    SELECT %I.hmac(p_payload, p_secret, 'sha256');
                $body$;
                $fn$,
                v_ext_schema
            );
        END;
        $$;
        """
    )
    _grant_internal("billing_ledger._sha256_hex(text)")
    _grant_internal("billing_ledger._hmac_sha256_bytes(bytea, bytea)")

    # ------------------------------------------------------------------
    # 4. Strict canonical parsing and constant-time-style comparison
    #    (Note: PL/pgSQL cannot guarantee hardware-level constant-time
    #    execution; fixed-length XOR loop avoids early exit on mismatch.)
    # ------------------------------------------------------------------
    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger._constant_time_equal_bytes(
            p_a bytea,
            p_b bytea
        )
        RETURNS boolean
        LANGUAGE plpgsql
        IMMUTABLE
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_len_a integer;
            v_len_b integer;
            v_diff  integer := 0;
            v_idx   integer;
        BEGIN
            IF p_a IS NULL OR p_b IS NULL THEN
                RETURN false;
            END IF;
            v_len_a := pg_catalog.octet_length(p_a);
            v_len_b := pg_catalog.octet_length(p_b);
            IF v_len_a = 0 OR v_len_a <> v_len_b THEN
                RETURN false;
            END IF;
            FOR v_idx IN 0 .. (v_len_a - 1) LOOP
                v_diff := v_diff | (pg_catalog.get_byte(p_a, v_idx) # pg_catalog.get_byte(p_b, v_idx));
            END LOOP;
            RETURN v_diff = 0;
        END;
        $$;
        """
    )
    _grant_internal("billing_ledger._constant_time_equal_bytes(bytea, bytea)")

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger._b64url_decode_strict(p_input text)
        RETURNS bytea
        LANGUAGE plpgsql
        IMMUTABLE
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_len       integer;
            v_padded    text;
            v_bytes     bytea;
            v_roundtrip text;
        BEGIN
            IF p_input IS NULL OR pg_catalog.length(p_input) = 0 THEN
                RAISE EXCEPTION 'Invalid base64url token segment: empty';
            END IF;
            IF p_input ~ E'[\\r\\n]' THEN
                RAISE EXCEPTION 'Invalid base64url token segment: contains newline';
            END IF;
            IF p_input !~ '\A[A-Za-z0-9_-]+\Z' THEN
                RAISE EXCEPTION 'Invalid base64url token segment: illegal character';
            END IF;
            v_len := pg_catalog.length(p_input);
            IF (v_len % 4) = 1 THEN
                RAISE EXCEPTION 'Invalid base64url token segment: illegal length';
            END IF;

            v_padded := pg_catalog.translate(p_input, '-_', '+/');
            CASE (v_len % 4)
                WHEN 2 THEN v_padded := v_padded || '==';
                WHEN 3 THEN v_padded := v_padded || '=';
                ELSE NULL;
            END CASE;

            v_bytes := pg_catalog.decode(v_padded, 'base64');
            v_roundtrip := pg_catalog.rtrim(
                pg_catalog.translate(
                    pg_catalog.replace(pg_catalog.encode(v_bytes, 'base64'), pg_catalog.chr(10), ''),
                    '+/',
                    '-_'
                ),
                '='
            );
            IF v_roundtrip <> p_input THEN
                RAISE EXCEPTION 'Invalid base64url token segment: non-canonical encoding';
            END IF;
            RETURN v_bytes;
        END;
        $$;
        """
    )
    _grant_internal("billing_ledger._b64url_decode_strict(text)")

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger._b64url_decode_utf8_strict(p_input text)
        RETURNS text
        LANGUAGE plpgsql
        IMMUTABLE
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_bytes bytea;
            v_text  text;
        BEGIN
            v_bytes := billing_ledger._b64url_decode_strict(p_input);
            IF POSITION(pg_catalog.decode('00', 'hex') IN v_bytes) > 0 THEN
                RAISE EXCEPTION 'Invalid token segment: contains NUL byte';
            END IF;
            v_text := pg_catalog.convert_from(v_bytes, 'UTF8');
            RETURN v_text;
        END;
        $$;
        """
    )
    _grant_internal("billing_ledger._b64url_decode_utf8_strict(text)")

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger._assert_uuid_claim(
            p_claim      text,
            p_expected   uuid,
            p_nullable   boolean,
            p_field_name text
        )
        RETURNS void
        LANGUAGE plpgsql
        IMMUTABLE
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        BEGIN
            IF p_expected IS NULL THEN
                IF NOT p_nullable OR p_claim IS DISTINCT FROM '-' THEN
                    RAISE EXCEPTION 'Auth claim mismatch for %', p_field_name;
                END IF;
                RETURN;
            END IF;
            IF p_claim IS NULL
               OR p_claim !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
               OR p_claim::uuid <> p_expected THEN
                RAISE EXCEPTION 'Auth claim mismatch for %', p_field_name;
            END IF;
        END;
        $$;
        """
    )
    _grant_internal("billing_ledger._assert_uuid_claim(text, uuid, boolean, text)")

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger._assert_b64url_text_claim(
            p_claim      text,
            p_expected   text,
            p_nullable   boolean,
            p_field_name text
        )
        RETURNS void
        LANGUAGE plpgsql
        IMMUTABLE
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_decoded text;
        BEGIN
            IF p_expected IS NULL THEN
                IF NOT p_nullable OR p_claim IS DISTINCT FROM '-' THEN
                    RAISE EXCEPTION 'Auth claim mismatch for %', p_field_name;
                END IF;
                RETURN;
            END IF;
            v_decoded := billing_ledger._b64url_decode_utf8_strict(p_claim);
            IF v_decoded IS DISTINCT FROM p_expected THEN
                RAISE EXCEPTION 'Auth claim mismatch for %', p_field_name;
            END IF;
        END;
        $$;
        """
    )
    _grant_internal("billing_ledger._assert_b64url_text_claim(text, text, boolean, text)")

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger._assert_bigint_claim(
            p_claim      text,
            p_expected   bigint,
            p_nullable   boolean,
            p_field_name text
        )
        RETURNS void
        LANGUAGE plpgsql
        IMMUTABLE
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        BEGIN
            IF p_expected IS NULL THEN
                IF NOT p_nullable OR p_claim IS DISTINCT FROM '-' THEN
                    RAISE EXCEPTION 'Auth claim mismatch for %', p_field_name;
                END IF;
                RETURN;
            END IF;
            IF p_claim IS NULL
               OR p_claim !~ '^(0|[1-9][0-9]*)$'
               OR p_claim::bigint <> p_expected THEN
                RAISE EXCEPTION 'Auth claim mismatch for %', p_field_name;
            END IF;
        END;
        $$;
        """
    )
    _grant_internal("billing_ledger._assert_bigint_claim(text, bigint, boolean, text)")

    # ------------------------------------------------------------------
    # 5. Core HMAC envelope and audience verifiers
    # ------------------------------------------------------------------
    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger._verify_token_envelope(
            p_auth_token        text,
            p_expected_audience text,
            p_expected_op       text,
            p_expected_parts    integer
        )
        RETURNS TABLE(key_id varchar(32), parts text[])
        LANGUAGE plpgsql
        VOLATILE
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_segments      text[];
            v_key_id        text;
            v_payload_bytes bytea;
            v_payload_text  text;
            v_mac_bytes     bytea;
            v_expected_mac  bytea;
            v_secret_bytes  bytea;
            v_parts         text[];
            v_exp_epoch     bigint;
            v_clock_now     timestamptz;
            v_now_epoch     numeric;
        BEGIN
            IF p_auth_token IS NULL OR pg_catalog.length(p_auth_token) = 0 THEN
                RAISE EXCEPTION 'Billing auth token is required';
            END IF;
            IF p_auth_token ~ E'[\\r\\n[:space:]]' THEN
                RAISE EXCEPTION 'Billing auth token contains unexpected whitespace';
            END IF;

            v_segments := pg_catalog.string_to_array(p_auth_token, '.');
            IF pg_catalog.array_length(v_segments, 1) IS DISTINCT FROM 4 THEN
                RAISE EXCEPTION 'Billing auth token envelope must have exactly 4 segments';
            END IF;
            IF v_segments[1] IS DISTINCT FROM 'v1' THEN
                RAISE EXCEPTION 'Unsupported billing auth token version';
            END IF;

            v_key_id := v_segments[2];
            IF v_key_id IS NULL OR v_key_id !~ '\A[A-Za-z0-9_-]{1,32}\Z' THEN
                RAISE EXCEPTION 'Invalid billing auth key_id format';
            END IF;

            v_payload_bytes := billing_ledger._b64url_decode_strict(v_segments[3]);
            IF POSITION(pg_catalog.decode('00', 'hex') IN v_payload_bytes) > 0 THEN
                RAISE EXCEPTION 'Billing auth token payload contains NUL byte';
            END IF;
            v_payload_text := pg_catalog.convert_from(v_payload_bytes, 'UTF8');

            v_mac_bytes := billing_ledger._b64url_decode_strict(v_segments[4]);
            IF pg_catalog.octet_length(v_mac_bytes) <> 32 THEN
                RAISE EXCEPTION 'Invalid billing auth token signature length';
            END IF;

            v_clock_now := pg_catalog.clock_timestamp();

            SELECT k.secret_bytes
              INTO v_secret_bytes
              FROM billing_ledger.hmac_keys k
             WHERE k.key_id = v_key_id
               AND k.audience = p_expected_audience
               AND k.status IN ('active', 'rotating')
               AND k.revoked_at IS NULL
               AND v_clock_now >= k.not_before
               AND (k.expires_at IS NULL OR v_clock_now < k.expires_at);

            IF NOT FOUND OR v_secret_bytes IS NULL THEN
                RAISE EXCEPTION 'Billing auth key unavailable, revoked, or wrong audience';
            END IF;

            v_expected_mac := billing_ledger._hmac_sha256_bytes(v_payload_bytes, v_secret_bytes);
            IF NOT billing_ledger._constant_time_equal_bytes(v_mac_bytes, v_expected_mac) THEN
                RAISE EXCEPTION 'Invalid billing auth token signature';
            END IF;

            v_parts := pg_catalog.string_to_array(v_payload_text, '|');
            IF pg_catalog.array_length(v_parts, 1) IS DISTINCT FROM p_expected_parts THEN
                RAISE EXCEPTION 'Invalid billing auth token claim count';
            END IF;
            IF v_parts[1] IS DISTINCT FROM 'v1'
               OR v_parts[2] IS DISTINCT FROM v_key_id
               OR v_parts[3] IS DISTINCT FROM p_expected_audience
               OR v_parts[4] IS DISTINCT FROM p_expected_op THEN
                RAISE EXCEPTION 'Billing auth token header/audience/operation mismatch';
            END IF;

            -- exp_epoch occupies position 11 in all three audience token schemas.
            -- Approved expiry window (Stage 3C.1.2C.2.1 / C.2.2):
            --   accept: (clock_timestamp - 5s) <= exp_epoch <= (clock_timestamp + 65s)
            -- Use fractional-precision numeric epoch (no floor/truncation) so neither
            -- boundary is widened by sub-second rounding.
            IF v_parts[11] IS NULL OR v_parts[11] !~ '\A[1-9][0-9]*\Z' THEN
                RAISE EXCEPTION 'Invalid billing auth token expiry claim';
            END IF;
            v_exp_epoch := v_parts[11]::bigint;
            v_now_epoch := EXTRACT(epoch FROM v_clock_now);

            IF v_exp_epoch::numeric < (v_now_epoch - 5) THEN
                RAISE EXCEPTION 'Billing auth token has expired';
            END IF;
            IF v_exp_epoch::numeric > (v_now_epoch + 65) THEN
                RAISE EXCEPTION 'Billing auth token exceeds maximum allowed lifetime';
            END IF;

            RETURN QUERY SELECT v_key_id::varchar(32), v_parts;
        END;
        $$;
        """
    )
    _grant_internal(
        "billing_ledger._verify_token_envelope(text, text, text, integer)"
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger._verify_runtime_token(
            p_auth_token         text,
            p_expected_op        text,
            p_organization_id    uuid,
            p_credit_account_id  uuid,
            p_billing_period_id  uuid,
            p_pool_type          varchar(32),
            p_amount_credits     bigint,
            p_idempotency_key    varchar(128),
            p_generation_task_id uuid,
            p_provider           varchar(32),
            p_model_name         varchar(128),
            p_conversion_version varchar(32)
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
            SELECT t.key_id, t.parts
              INTO v_key_id, v_parts
              FROM billing_ledger._verify_token_envelope(
                  p_auth_token, 'aptlyst-billing-runtime', p_expected_op, 15
              ) t;

            PERFORM billing_ledger._assert_uuid_claim(v_parts[5], p_organization_id, false, 'organization_id');
            PERFORM billing_ledger._assert_uuid_claim(v_parts[6], p_credit_account_id, false, 'credit_account_id');
            PERFORM billing_ledger._assert_uuid_claim(v_parts[7], p_billing_period_id, false, 'billing_period_id');
            PERFORM billing_ledger._assert_b64url_text_claim(v_parts[8], p_pool_type::text, false, 'pool_type');
            PERFORM billing_ledger._assert_bigint_claim(v_parts[9], p_amount_credits, false, 'amount_credits');
            PERFORM billing_ledger._assert_b64url_text_claim(v_parts[10], p_idempotency_key::text, false, 'idempotency_key');
            PERFORM billing_ledger._assert_uuid_claim(v_parts[12], p_generation_task_id, true, 'generation_task_id');
            PERFORM billing_ledger._assert_b64url_text_claim(v_parts[13], p_provider::text, false, 'provider');
            PERFORM billing_ledger._assert_b64url_text_claim(v_parts[14], p_model_name::text, false, 'model_name');
            PERFORM billing_ledger._assert_b64url_text_claim(v_parts[15], p_conversion_version::text, false, 'conversion_version');

            RETURN v_key_id;
        END;
        $$;
        """
    )
    _grant_internal(
        "billing_ledger._verify_runtime_token("
        "text, text, uuid, uuid, uuid, varchar, bigint, varchar, uuid, varchar, varchar, varchar)"
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger._verify_admin_token(
            p_auth_token        text,
            p_expected_op       text,
            p_organization_id   uuid,
            p_credit_account_id uuid,
            p_billing_period_id uuid,
            p_pool_type         varchar(32),
            p_amount_credits    bigint,
            p_idempotency_key   varchar(128),
            p_reverses_entry_id uuid,
            p_reason            text,
            p_actor_user_id     uuid
        )
        RETURNS varchar(32)
        LANGUAGE plpgsql
        VOLATILE
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_key_id          varchar(32);
            v_parts           text[];
            v_expected_reason text;
            v_acct_nullable   boolean;
            v_amt_nullable    boolean;
            v_rev_nullable    boolean;
            v_reason_nullable boolean;
        BEGIN
            IF p_actor_user_id IS NULL THEN
                RAISE EXCEPTION 'actor_user_id is required for admin billing operations';
            END IF;

            SELECT t.key_id, t.parts
              INTO v_key_id, v_parts
              FROM billing_ledger._verify_token_envelope(
                  p_auth_token, 'aptlyst-billing-admin', p_expected_op, 14
              ) t;

            v_acct_nullable := (p_expected_op = 'provision');
            v_amt_nullable := (p_expected_op IN ('provision', 'expiry', 'reversal'));
            v_rev_nullable := (p_expected_op <> 'reversal');
            v_reason_nullable := (p_expected_op IN ('provision', 'expiry'));

            PERFORM billing_ledger._assert_uuid_claim(v_parts[5], p_organization_id, false, 'organization_id');
            PERFORM billing_ledger._assert_uuid_claim(v_parts[6], p_credit_account_id, v_acct_nullable, 'credit_account_id');
            PERFORM billing_ledger._assert_uuid_claim(v_parts[7], p_billing_period_id, false, 'billing_period_id');
            PERFORM billing_ledger._assert_b64url_text_claim(v_parts[8], p_pool_type::text, false, 'pool_type');
            PERFORM billing_ledger._assert_bigint_claim(v_parts[9], p_amount_credits, v_amt_nullable, 'amount_credits');
            PERFORM billing_ledger._assert_b64url_text_claim(v_parts[10], p_idempotency_key::text, false, 'idempotency_key');
            PERFORM billing_ledger._assert_uuid_claim(v_parts[12], p_reverses_entry_id, v_rev_nullable, 'reverses_entry_id');

            IF p_reason IS NULL THEN
                IF NOT v_reason_nullable OR v_parts[13] IS DISTINCT FROM '-' THEN
                    RAISE EXCEPTION 'Auth claim mismatch for reason_sha256';
                END IF;
            ELSE
                IF v_parts[13] IS NULL OR v_parts[13] !~ '^[0-9a-f]{64}$' THEN
                    RAISE EXCEPTION 'Invalid reason_sha256 claim format';
                END IF;
                v_expected_reason := billing_ledger._sha256_hex(p_reason);
                IF v_parts[13] IS DISTINCT FROM v_expected_reason THEN
                    RAISE EXCEPTION 'Auth claim mismatch for reason_sha256';
                END IF;
            END IF;

            PERFORM billing_ledger._assert_uuid_claim(v_parts[14], p_actor_user_id, false, 'actor_user_id');

            RETURN v_key_id;
        END;
        $$;
        """
    )
    _grant_internal(
        "billing_ledger._verify_admin_token("
        "text, text, uuid, uuid, uuid, varchar, bigint, varchar, uuid, text, uuid)"
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger._verify_read_token(
            p_auth_token        text,
            p_expected_op       text,
            p_organization_id   uuid,
            p_credit_account_id uuid,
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
            IF p_limit IS NULL OR p_limit < 1 OR p_limit > 1000 THEN
                RAISE EXCEPTION 'Invalid pagination limit (must be 1..1000)';
            END IF;
            IF p_offset IS NULL OR p_offset < 0 OR p_offset > 100000 THEN
                RAISE EXCEPTION 'Invalid pagination offset (must be 0..100000)';
            END IF;

            SELECT t.key_id, t.parts
              INTO v_key_id, v_parts
              FROM billing_ledger._verify_token_envelope(
                  p_auth_token, 'aptlyst-billing-read', p_expected_op, 11
              ) t;

            -- All account identity fields are mandatory (no broad tenant scans).
            PERFORM billing_ledger._assert_uuid_claim(v_parts[5], p_organization_id, false, 'organization_id');
            PERFORM billing_ledger._assert_uuid_claim(v_parts[6], p_credit_account_id, false, 'credit_account_id');
            PERFORM billing_ledger._assert_uuid_claim(v_parts[7], p_billing_period_id, false, 'billing_period_id');
            PERFORM billing_ledger._assert_b64url_text_claim(v_parts[8], p_pool_type::text, false, 'pool_type');
            PERFORM billing_ledger._assert_bigint_claim(v_parts[9], p_limit::bigint, false, 'limit');
            PERFORM billing_ledger._assert_bigint_claim(v_parts[10], p_offset::bigint, false, 'offset');

            RETURN v_key_id;
        END;
        $$;
        """
    )
    _grant_internal(
        "billing_ledger._verify_read_token("
        "text, text, uuid, uuid, uuid, varchar, integer, integer)"
    )

    # ------------------------------------------------------------------
    # 6. Ledger BEFORE INSERT validator and AFTER INSERT counter applier
    # ------------------------------------------------------------------
    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.validate_ledger_entry_insert()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_account      public.credit_accounts%ROWTYPE;
            v_available    bigint;
            v_target_type  varchar(24);
            v_target_amt   bigint;
        BEGIN
            IF NEW.amount_credits IS NULL OR NEW.amount_credits <= 0 THEN
                RAISE EXCEPTION 'Ledger amount_credits must be positive';
            END IF;

            SELECT *
              INTO v_account
              FROM public.credit_accounts a
             WHERE a.id                = NEW.credit_account_id
               AND a.organization_id   = NEW.organization_id
               AND a.billing_period_id = NEW.billing_period_id
               AND a.pool_type         = NEW.pool_type
             FOR UPDATE;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'Credit account identity not found for ledger insert';
            END IF;

            v_available := v_account.granted_credits
                         - v_account.consumed_credits
                         - v_account.reserved_credits
                         - v_account.expired_credits;

            CASE NEW.entry_type
                WHEN 'trial_grant', 'renewal_grant' THEN
                    IF v_account.status <> 'active' THEN
                        RAISE EXCEPTION 'Grants are only permitted on active credit accounts (got %)',
                            v_account.status;
                    END IF;

                WHEN 'reserve' THEN
                    IF v_account.status <> 'active' THEN
                        RAISE EXCEPTION 'Reservations are only permitted on active credit accounts (got %)',
                            v_account.status;
                    END IF;
                    IF v_available < NEW.amount_credits THEN
                        RAISE EXCEPTION 'Insufficient available credits: available=%, requested=%',
                            v_available, NEW.amount_credits;
                    END IF;

                WHEN 'consume' THEN
                    IF v_account.status NOT IN ('active', 'closing') THEN
                        RAISE EXCEPTION 'Consume is not permitted on account status %', v_account.status;
                    END IF;
                    IF v_account.reserved_credits < NEW.amount_credits THEN
                        RAISE EXCEPTION 'Insufficient reserved credits for consume: reserved=%, requested=%',
                            v_account.reserved_credits, NEW.amount_credits;
                    END IF;

                WHEN 'release' THEN
                    IF v_account.status <> 'active' THEN
                        RAISE EXCEPTION 'Closing/closed accounts must use release_and_expire (status=%)',
                            v_account.status;
                    END IF;
                    IF v_account.reserved_credits < NEW.amount_credits THEN
                        RAISE EXCEPTION 'Insufficient reserved credits for release: reserved=%, requested=%',
                            v_account.reserved_credits, NEW.amount_credits;
                    END IF;

                WHEN 'release_and_expire' THEN
                    IF v_account.status <> 'closing' THEN
                        RAISE EXCEPTION 'release_and_expire is only permitted on closing accounts (got %)',
                            v_account.status;
                    END IF;
                    IF v_account.reserved_credits < NEW.amount_credits THEN
                        RAISE EXCEPTION 'Insufficient reserved credits for release_and_expire: reserved=%, requested=%',
                            v_account.reserved_credits, NEW.amount_credits;
                    END IF;

                WHEN 'expiry' THEN
                    IF v_account.status <> 'active' THEN
                        RAISE EXCEPTION 'Expiry is only permitted on active accounts (got %)', v_account.status;
                    END IF;
                    IF v_available <> NEW.amount_credits THEN
                        RAISE EXCEPTION 'Expiry amount (%) must exactly equal available balance (%)',
                            NEW.amount_credits, v_available;
                    END IF;

                WHEN 'overrun' THEN
                    IF v_account.status NOT IN ('active', 'closing') THEN
                        RAISE EXCEPTION 'Overrun is not permitted on closed accounts';
                    END IF;

                WHEN 'reversal' THEN
                    IF v_account.status = 'closed' THEN
                        RAISE EXCEPTION 'Reversals are prohibited on closed credit accounts';
                    END IF;
                    IF NEW.reverses_entry_id IS NULL THEN
                        RAISE EXCEPTION 'Reversal entry requires reverses_entry_id';
                    END IF;

                    SELECT e.entry_type, e.amount_credits
                      INTO v_target_type, v_target_amt
                      FROM public.credit_ledger_entries e
                     WHERE e.id                = NEW.reverses_entry_id
                       AND e.credit_account_id = NEW.credit_account_id
                       AND e.organization_id   = NEW.organization_id
                       AND e.billing_period_id = NEW.billing_period_id
                       AND e.pool_type         = NEW.pool_type;

                    IF NOT FOUND THEN
                        RAISE EXCEPTION 'Reversal target entry not found for account identity';
                    END IF;
                    IF v_target_type NOT IN ('trial_grant', 'renewal_grant', 'consume') THEN
                        RAISE EXCEPTION 'Entry type % cannot be reversed in v1', v_target_type;
                    END IF;
                    IF NEW.amount_credits <> v_target_amt THEN
                        RAISE EXCEPTION 'Reversal must match exact target amount: target=%, got=%',
                            v_target_amt, NEW.amount_credits;
                    END IF;
                    IF v_target_type IN ('trial_grant', 'renewal_grant') THEN
                        IF v_account.status <> 'active' THEN
                            RAISE EXCEPTION 'Grant reversal is only permitted on active accounts (got %)',
                                v_account.status;
                        END IF;
                        IF v_available < NEW.amount_credits THEN
                            RAISE EXCEPTION 'Insufficient available balance for grant reversal (fungible-pool policy)';
                        END IF;
                    ELSIF v_target_type = 'consume' THEN
                        IF v_account.consumed_credits < NEW.amount_credits THEN
                            RAISE EXCEPTION 'Insufficient consumed credits for consume reversal';
                        END IF;
                    END IF;

                ELSE
                    RAISE EXCEPTION 'Unsupported ledger entry_type: %', NEW.entry_type;
            END CASE;

            RETURN NEW;
        END;
        $$;
        """
    )
    _grant_internal("billing_ledger.validate_ledger_entry_insert()")

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.apply_ledger_entry_to_account()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_target_type varchar(24);
        BEGIN
            CASE NEW.entry_type
                WHEN 'trial_grant', 'renewal_grant' THEN
                    UPDATE public.credit_accounts
                       SET granted_credits = granted_credits + NEW.amount_credits,
                           updated_at      = pg_catalog.now()
                     WHERE id = NEW.credit_account_id;

                WHEN 'reserve' THEN
                    UPDATE public.credit_accounts
                       SET reserved_credits = reserved_credits + NEW.amount_credits,
                           updated_at       = pg_catalog.now()
                     WHERE id = NEW.credit_account_id;

                WHEN 'consume' THEN
                    UPDATE public.credit_accounts
                       SET reserved_credits = reserved_credits - NEW.amount_credits,
                           consumed_credits = consumed_credits + NEW.amount_credits,
                           updated_at       = pg_catalog.now()
                     WHERE id = NEW.credit_account_id;

                WHEN 'release' THEN
                    UPDATE public.credit_accounts
                       SET reserved_credits = reserved_credits - NEW.amount_credits,
                           updated_at       = pg_catalog.now()
                     WHERE id = NEW.credit_account_id;

                WHEN 'release_and_expire' THEN
                    -- Atomic single-row UPDATE keeps available_credits = 0 on closing accounts.
                    UPDATE public.credit_accounts
                       SET reserved_credits = reserved_credits - NEW.amount_credits,
                           expired_credits  = expired_credits + NEW.amount_credits,
                           updated_at       = pg_catalog.now()
                     WHERE id = NEW.credit_account_id;

                WHEN 'expiry' THEN
                    UPDATE public.credit_accounts
                       SET expired_credits = expired_credits + NEW.amount_credits,
                           updated_at      = pg_catalog.now()
                     WHERE id = NEW.credit_account_id;

                WHEN 'overrun' THEN
                    UPDATE public.credit_accounts
                       SET absorbed_overrun_credits = absorbed_overrun_credits + NEW.amount_credits,
                           updated_at               = pg_catalog.now()
                     WHERE id = NEW.credit_account_id;

                WHEN 'reversal' THEN
                    SELECT e.entry_type
                      INTO v_target_type
                      FROM public.credit_ledger_entries e
                     WHERE e.id = NEW.reverses_entry_id;

                    IF v_target_type IN ('trial_grant', 'renewal_grant') THEN
                        UPDATE public.credit_accounts
                           SET granted_credits = granted_credits - NEW.amount_credits,
                               updated_at      = pg_catalog.now()
                         WHERE id = NEW.credit_account_id;
                    ELSIF v_target_type = 'consume' THEN
                        UPDATE public.credit_accounts
                           SET consumed_credits = consumed_credits - NEW.amount_credits,
                               updated_at       = pg_catalog.now()
                         WHERE id = NEW.credit_account_id;
                    ELSE
                        RAISE EXCEPTION 'Unsupported reversal target entry_type: %', v_target_type;
                    END IF;

                ELSE
                    RAISE EXCEPTION 'Unsupported ledger entry_type: %', NEW.entry_type;
            END CASE;

            RETURN NULL;
        END;
        $$;
        """
    )
    _grant_internal("billing_ledger.apply_ledger_entry_to_account()")

    op.execute(
        """
        CREATE TRIGGER trg_credit_ledger_validate_insert
            BEFORE INSERT ON public.credit_ledger_entries
            FOR EACH ROW EXECUTE FUNCTION billing_ledger.validate_ledger_entry_insert();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_credit_ledger_apply_balance
            AFTER INSERT ON public.credit_ledger_entries
            FOR EACH ROW EXECUTE FUNCTION billing_ledger.apply_ledger_entry_to_account();
        """
    )

    # ------------------------------------------------------------------
    # 7. Internal lock/replay helpers
    #    Canonical lock order: 0A -> 0B -> 1 -> 2 -> 3A -> 3B
    #    RPCs acquire Level 1 (organization_billing_periods) before
    #    Level 3A (credit_accounts). Callers holding Level 0A/2 must
    #    acquire them before calling these RPCs. No RPC locks 3B.
    # ------------------------------------------------------------------
    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger._lock_period_and_account(
            p_organization_id   uuid,
            p_credit_account_id uuid,
            p_billing_period_id uuid,
            p_pool_type         varchar(32)
        )
        RETURNS public.credit_accounts
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_period_org_id uuid;
            v_account       public.credit_accounts%ROWTYPE;
        BEGIN
            -- Level 1: organization_billing_periods row lock
            SELECT bp.organization_id
              INTO v_period_org_id
              FROM public.organization_billing_periods bp
             WHERE bp.id = p_billing_period_id
             FOR UPDATE;

            IF NOT FOUND OR v_period_org_id IS DISTINCT FROM p_organization_id THEN
                RAISE EXCEPTION 'Billing period not found or does not belong to organization';
            END IF;

            -- Level 3A: credit_accounts row lock
            SELECT *
              INTO v_account
              FROM public.credit_accounts a
             WHERE a.id                = p_credit_account_id
               AND a.organization_id   = p_organization_id
               AND a.billing_period_id = p_billing_period_id
               AND a.pool_type         = p_pool_type
             FOR UPDATE;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'Credit account not found for specified organization, period, and pool';
            END IF;

            RETURN v_account;
        END;
        $$;
        """
    )
    _grant_internal("billing_ledger._lock_period_and_account(uuid, uuid, uuid, varchar)")

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger._maybe_finalize_closing_account(
            p_account           public.credit_accounts,
            p_idempotency_key   varchar(128),
            p_auth_key_id       varchar(32),
            p_actor_role        varchar(64)
        )
        RETURNS void
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_reserved  bigint;
            v_close_key varchar(128);
            v_fp        varchar(64);
        BEGIN
            IF p_account.status <> 'closing' THEN
                RETURN;
            END IF;

            SELECT a.reserved_credits
              INTO v_reserved
              FROM public.credit_accounts a
             WHERE a.id = p_account.id;

            IF v_reserved = 0 THEN
                UPDATE public.credit_accounts
                   SET status     = 'closed',
                       updated_at = pg_catalog.now()
                 WHERE id = p_account.id
                   AND status = 'closing'
                   AND reserved_credits = 0;

                v_close_key := pg_catalog.left(p_idempotency_key || pg_catalog.chr(58) || 'final_close', 128);
                v_fp := billing_ledger._sha256_hex(
                    'closed_on_final_settlement|'
                    || p_account.organization_id::text || '|'
                    || p_account.id::text || '|'
                    || p_account.billing_period_id::text || '|'
                    || p_account.pool_type || '|'
                    || p_idempotency_key
                );

                INSERT INTO public.credit_account_lifecycle_events (
                    id, organization_id, credit_account_id, billing_period_id,
                    pool_type, event_type, previous_status, new_status,
                    expired_amount, ledger_entry_id, idempotency_key,
                    context_fingerprint, auth_key_id, actor_role
                ) VALUES (
                    pg_catalog.gen_random_uuid(),
                    p_account.organization_id,
                    p_account.id,
                    p_account.billing_period_id,
                    p_account.pool_type,
                    'closed_on_final_settlement',
                    'closing',
                    'closed',
                    0,
                    NULL,
                    v_close_key,
                    v_fp,
                    p_auth_key_id,
                    p_actor_role
                );
            END IF;
        END;
        $$;
        """
    )
    _grant_internal(
        "billing_ledger._maybe_finalize_closing_account(public.credit_accounts, varchar, varchar, varchar)"
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger._fetch_idempotent_ledger_replay(
            p_organization_id   uuid,
            p_credit_account_id uuid,
            p_billing_period_id uuid,
            p_pool_type         varchar(32),
            p_entry_type        varchar(24),
            p_amount_credits    bigint,
            p_idempotency_key   varchar(128)
        )
        RETURNS public.credit_ledger_entries
        LANGUAGE plpgsql
        STABLE
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_existing public.credit_ledger_entries%ROWTYPE;
        BEGIN
            SELECT *
              INTO v_existing
              FROM public.credit_ledger_entries e
             WHERE e.organization_id = p_organization_id
               AND e.idempotency_key = p_idempotency_key;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'IDEMPOTENCY_SNAPSHOT_RETRY: conflicting idempotency key not visible in snapshot';
            END IF;

            IF v_existing.credit_account_id IS DISTINCT FROM p_credit_account_id
               OR v_existing.billing_period_id IS DISTINCT FROM p_billing_period_id
               OR v_existing.pool_type IS DISTINCT FROM p_pool_type
               OR (p_entry_type IS NOT NULL AND v_existing.entry_type IS DISTINCT FROM p_entry_type)
               OR (p_amount_credits IS NOT NULL AND v_existing.amount_credits IS DISTINCT FROM p_amount_credits) THEN
                RAISE EXCEPTION 'Idempotency key conflict: parameters differ from existing ledger entry';
            END IF;

            RETURN v_existing;
        END;
        $$;
        """
    )
    _grant_internal(
        "billing_ledger._fetch_idempotent_ledger_replay(uuid, uuid, uuid, varchar, varchar, bigint, varchar)"
    )

    # ------------------------------------------------------------------
    # 8. Runtime RPCs (1–4) — EXECUTE granted to aptlyst_app ONLY
    # ------------------------------------------------------------------
    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.reserve_credits(
            p_organization_id    uuid,
            p_credit_account_id  uuid,
            p_billing_period_id  uuid,
            p_pool_type          varchar(32),
            p_amount_credits     bigint,
            p_idempotency_key    varchar(128),
            p_generation_task_id uuid,
            p_provider           varchar(32),
            p_model_name         varchar(128),
            p_conversion_version varchar(32),
            p_auth_token         text
        )
        RETURNS public.credit_ledger_entries
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_key_id     varchar(32);
            v_account    public.credit_accounts%ROWTYPE;
            v_entry      public.credit_ledger_entries%ROWTYPE;
            v_constraint text;
        BEGIN
            v_key_id := billing_ledger._verify_runtime_token(
                p_auth_token, 'reserve',
                p_organization_id, p_credit_account_id, p_billing_period_id,
                p_pool_type, p_amount_credits, p_idempotency_key,
                p_generation_task_id, p_provider, p_model_name, p_conversion_version
            );

            v_account := billing_ledger._lock_period_and_account(
                p_organization_id, p_credit_account_id, p_billing_period_id, p_pool_type
            );

            SELECT *
              INTO v_entry
              FROM public.credit_ledger_entries e
             WHERE e.organization_id = p_organization_id
               AND e.idempotency_key = p_idempotency_key;
            IF FOUND THEN
                RETURN billing_ledger._fetch_idempotent_ledger_replay(
                    p_organization_id, p_credit_account_id, p_billing_period_id,
                    p_pool_type, 'reserve', p_amount_credits, p_idempotency_key
                );
            END IF;

            BEGIN
                INSERT INTO public.credit_ledger_entries (
                    id, credit_account_id, organization_id, billing_period_id,
                    pool_type, entry_type, amount_credits, idempotency_key,
                    generation_task_id, provider, model_name, conversion_version
                ) VALUES (
                    pg_catalog.gen_random_uuid(),
                    p_credit_account_id, p_organization_id, p_billing_period_id,
                    p_pool_type, 'reserve', p_amount_credits, p_idempotency_key,
                    p_generation_task_id, p_provider, p_model_name, p_conversion_version
                )
                RETURNING * INTO v_entry;
            EXCEPTION WHEN unique_violation THEN
                GET STACKED DIAGNOSTICS v_constraint = CONSTRAINT_NAME;
                IF v_constraint = 'uq_credit_ledger_org_idempotency_key' THEN
                    RETURN billing_ledger._fetch_idempotent_ledger_replay(
                        p_organization_id, p_credit_account_id, p_billing_period_id,
                        p_pool_type, 'reserve', p_amount_credits, p_idempotency_key
                    );
                END IF;
                RAISE;
            END;

            RETURN v_entry;
        END;
        $$;
        """
    )
    _grant_execute(
        "billing_ledger.reserve_credits("
        "uuid, uuid, uuid, varchar, bigint, varchar, uuid, varchar, varchar, varchar, text)",
        ("aptlyst_app",),
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.consume_credits(
            p_organization_id    uuid,
            p_credit_account_id  uuid,
            p_billing_period_id  uuid,
            p_pool_type          varchar(32),
            p_amount_credits     bigint,
            p_idempotency_key    varchar(128),
            p_generation_task_id uuid,
            p_provider           varchar(32),
            p_model_name         varchar(128),
            p_conversion_version varchar(32),
            p_auth_token         text
        )
        RETURNS public.credit_ledger_entries
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_key_id     varchar(32);
            v_account    public.credit_accounts%ROWTYPE;
            v_entry      public.credit_ledger_entries%ROWTYPE;
            v_constraint text;
        BEGIN
            v_key_id := billing_ledger._verify_runtime_token(
                p_auth_token, 'consume',
                p_organization_id, p_credit_account_id, p_billing_period_id,
                p_pool_type, p_amount_credits, p_idempotency_key,
                p_generation_task_id, p_provider, p_model_name, p_conversion_version
            );

            v_account := billing_ledger._lock_period_and_account(
                p_organization_id, p_credit_account_id, p_billing_period_id, p_pool_type
            );

            SELECT *
              INTO v_entry
              FROM public.credit_ledger_entries e
             WHERE e.organization_id = p_organization_id
               AND e.idempotency_key = p_idempotency_key;
            IF FOUND THEN
                RETURN billing_ledger._fetch_idempotent_ledger_replay(
                    p_organization_id, p_credit_account_id, p_billing_period_id,
                    p_pool_type, 'consume', p_amount_credits, p_idempotency_key
                );
            END IF;

            BEGIN
                INSERT INTO public.credit_ledger_entries (
                    id, credit_account_id, organization_id, billing_period_id,
                    pool_type, entry_type, amount_credits, idempotency_key,
                    generation_task_id, provider, model_name, conversion_version
                ) VALUES (
                    pg_catalog.gen_random_uuid(),
                    p_credit_account_id, p_organization_id, p_billing_period_id,
                    p_pool_type, 'consume', p_amount_credits, p_idempotency_key,
                    p_generation_task_id, p_provider, p_model_name, p_conversion_version
                )
                RETURNING * INTO v_entry;
            EXCEPTION WHEN unique_violation THEN
                GET STACKED DIAGNOSTICS v_constraint = CONSTRAINT_NAME;
                IF v_constraint = 'uq_credit_ledger_org_idempotency_key' THEN
                    RETURN billing_ledger._fetch_idempotent_ledger_replay(
                        p_organization_id, p_credit_account_id, p_billing_period_id,
                        p_pool_type, 'consume', p_amount_credits, p_idempotency_key
                    );
                END IF;
                RAISE;
            END;

            PERFORM billing_ledger._maybe_finalize_closing_account(
                v_account, p_idempotency_key, v_key_id, 'aptlyst_app'
            );

            RETURN v_entry;
        END;
        $$;
        """
    )
    _grant_execute(
        "billing_ledger.consume_credits("
        "uuid, uuid, uuid, varchar, bigint, varchar, uuid, varchar, varchar, varchar, text)",
        ("aptlyst_app",),
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.release_credits(
            p_organization_id    uuid,
            p_credit_account_id  uuid,
            p_billing_period_id  uuid,
            p_pool_type          varchar(32),
            p_amount_credits     bigint,
            p_idempotency_key    varchar(128),
            p_generation_task_id uuid,
            p_provider           varchar(32),
            p_model_name         varchar(128),
            p_conversion_version varchar(32),
            p_auth_token         text
        )
        RETURNS public.credit_ledger_entries
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_key_id     varchar(32);
            v_account    public.credit_accounts%ROWTYPE;
            v_entry_type varchar(24);
            v_entry      public.credit_ledger_entries%ROWTYPE;
            v_constraint text;
        BEGIN
            v_key_id := billing_ledger._verify_runtime_token(
                p_auth_token, 'release',
                p_organization_id, p_credit_account_id, p_billing_period_id,
                p_pool_type, p_amount_credits, p_idempotency_key,
                p_generation_task_id, p_provider, p_model_name, p_conversion_version
            );

            v_account := billing_ledger._lock_period_and_account(
                p_organization_id, p_credit_account_id, p_billing_period_id, p_pool_type
            );

            SELECT *
              INTO v_entry
              FROM public.credit_ledger_entries e
             WHERE e.organization_id = p_organization_id
               AND e.idempotency_key = p_idempotency_key;
            IF FOUND THEN
                IF v_entry.entry_type NOT IN ('release', 'release_and_expire') THEN
                    RAISE EXCEPTION 'Idempotency key conflict: existing entry_type is %', v_entry.entry_type;
                END IF;
                RETURN billing_ledger._fetch_idempotent_ledger_replay(
                    p_organization_id, p_credit_account_id, p_billing_period_id,
                    p_pool_type, NULL, p_amount_credits, p_idempotency_key
                );
            END IF;

            -- Closing accounts atomically release & expire in a single row update.
            v_entry_type := CASE
                WHEN v_account.status = 'closing' THEN 'release_and_expire'
                ELSE 'release'
            END;

            BEGIN
                INSERT INTO public.credit_ledger_entries (
                    id, credit_account_id, organization_id, billing_period_id,
                    pool_type, entry_type, amount_credits, idempotency_key,
                    generation_task_id, provider, model_name, conversion_version
                ) VALUES (
                    pg_catalog.gen_random_uuid(),
                    p_credit_account_id, p_organization_id, p_billing_period_id,
                    p_pool_type, v_entry_type, p_amount_credits, p_idempotency_key,
                    p_generation_task_id, p_provider, p_model_name, p_conversion_version
                )
                RETURNING * INTO v_entry;
            EXCEPTION WHEN unique_violation THEN
                GET STACKED DIAGNOSTICS v_constraint = CONSTRAINT_NAME;
                IF v_constraint = 'uq_credit_ledger_org_idempotency_key' THEN
                    v_entry := billing_ledger._fetch_idempotent_ledger_replay(
                        p_organization_id, p_credit_account_id, p_billing_period_id,
                        p_pool_type, NULL, p_amount_credits, p_idempotency_key
                    );
                    IF v_entry.entry_type NOT IN ('release', 'release_and_expire') THEN
                        RAISE EXCEPTION 'Idempotency key conflict: existing entry_type is %', v_entry.entry_type;
                    END IF;
                    RETURN v_entry;
                END IF;
                RAISE;
            END;

            PERFORM billing_ledger._maybe_finalize_closing_account(
                v_account, p_idempotency_key, v_key_id, 'aptlyst_app'
            );

            RETURN v_entry;
        END;
        $$;
        """
    )
    _grant_execute(
        "billing_ledger.release_credits("
        "uuid, uuid, uuid, varchar, bigint, varchar, uuid, varchar, varchar, varchar, text)",
        ("aptlyst_app",),
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.record_overrun(
            p_organization_id    uuid,
            p_credit_account_id  uuid,
            p_billing_period_id  uuid,
            p_pool_type          varchar(32),
            p_amount_credits     bigint,
            p_idempotency_key    varchar(128),
            p_generation_task_id uuid,
            p_provider           varchar(32),
            p_model_name         varchar(128),
            p_conversion_version varchar(32),
            p_auth_token         text
        )
        RETURNS public.credit_ledger_entries
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_key_id     varchar(32);
            v_account    public.credit_accounts%ROWTYPE;
            v_entry      public.credit_ledger_entries%ROWTYPE;
            v_constraint text;
        BEGIN
            v_key_id := billing_ledger._verify_runtime_token(
                p_auth_token, 'overrun',
                p_organization_id, p_credit_account_id, p_billing_period_id,
                p_pool_type, p_amount_credits, p_idempotency_key,
                p_generation_task_id, p_provider, p_model_name, p_conversion_version
            );

            v_account := billing_ledger._lock_period_and_account(
                p_organization_id, p_credit_account_id, p_billing_period_id, p_pool_type
            );

            SELECT *
              INTO v_entry
              FROM public.credit_ledger_entries e
             WHERE e.organization_id = p_organization_id
               AND e.idempotency_key = p_idempotency_key;
            IF FOUND THEN
                RETURN billing_ledger._fetch_idempotent_ledger_replay(
                    p_organization_id, p_credit_account_id, p_billing_period_id,
                    p_pool_type, 'overrun', p_amount_credits, p_idempotency_key
                );
            END IF;

            BEGIN
                INSERT INTO public.credit_ledger_entries (
                    id, credit_account_id, organization_id, billing_period_id,
                    pool_type, entry_type, amount_credits, idempotency_key,
                    generation_task_id, provider, model_name, conversion_version
                ) VALUES (
                    pg_catalog.gen_random_uuid(),
                    p_credit_account_id, p_organization_id, p_billing_period_id,
                    p_pool_type, 'overrun', p_amount_credits, p_idempotency_key,
                    p_generation_task_id, p_provider, p_model_name, p_conversion_version
                )
                RETURNING * INTO v_entry;
            EXCEPTION WHEN unique_violation THEN
                GET STACKED DIAGNOSTICS v_constraint = CONSTRAINT_NAME;
                IF v_constraint = 'uq_credit_ledger_org_idempotency_key' THEN
                    RETURN billing_ledger._fetch_idempotent_ledger_replay(
                        p_organization_id, p_credit_account_id, p_billing_period_id,
                        p_pool_type, 'overrun', p_amount_credits, p_idempotency_key
                    );
                END IF;
                RAISE;
            END;

            RETURN v_entry;
        END;
        $$;
        """
    )
    _grant_execute(
        "billing_ledger.record_overrun("
        "uuid, uuid, uuid, varchar, bigint, varchar, uuid, varchar, varchar, varchar, text)",
        ("aptlyst_app",),
    )

    # ------------------------------------------------------------------
    # 9. Billing Admin RPCs (5–9) — EXECUTE granted to aptlyst_billing ONLY
    # ------------------------------------------------------------------
    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.provision_credit_account(
            p_organization_id   uuid,
            p_billing_period_id uuid,
            p_pool_type         varchar(32),
            p_idempotency_key   varchar(128),
            p_actor_user_id     uuid,
            p_auth_token        text
        )
        RETURNS public.credit_accounts
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_key_id        varchar(32);
            v_period_org_id uuid;
            v_account       public.credit_accounts%ROWTYPE;
            v_constraint    text;
            v_fp            varchar(64);
        BEGIN
            v_key_id := billing_ledger._verify_admin_token(
                p_auth_token, 'provision',
                p_organization_id, NULL, p_billing_period_id,
                p_pool_type, NULL, p_idempotency_key,
                NULL, NULL, p_actor_user_id
            );

            -- Level 1: lock billing period and independently validate org ownership.
            SELECT bp.organization_id
              INTO v_period_org_id
              FROM public.organization_billing_periods bp
             WHERE bp.id = p_billing_period_id
             FOR UPDATE;

            IF NOT FOUND OR v_period_org_id IS DISTINCT FROM p_organization_id THEN
                RAISE EXCEPTION 'Billing period not found or does not belong to organization';
            END IF;

            SELECT *
              INTO v_account
              FROM public.credit_accounts a
             WHERE a.organization_id   = p_organization_id
               AND a.billing_period_id = p_billing_period_id
               AND a.pool_type         = p_pool_type;
            IF FOUND THEN
                RETURN v_account;
            END IF;

            BEGIN
                INSERT INTO public.credit_accounts (
                    id, organization_id, billing_period_id, pool_type, status,
                    granted_credits, consumed_credits, reserved_credits,
                    expired_credits, absorbed_overrun_credits
                ) VALUES (
                    pg_catalog.gen_random_uuid(),
                    p_organization_id, p_billing_period_id, p_pool_type, 'active',
                    0, 0, 0, 0, 0
                )
                RETURNING * INTO v_account;

                v_fp := billing_ledger._sha256_hex(
                    'provisioned|'
                    || p_organization_id::text || '|'
                    || v_account.id::text || '|'
                    || p_billing_period_id::text || '|'
                    || p_pool_type || '|'
                    || p_actor_user_id::text || '|'
                    || p_idempotency_key
                );

                INSERT INTO public.credit_account_lifecycle_events (
                    id, organization_id, credit_account_id, billing_period_id,
                    pool_type, event_type, previous_status, new_status,
                    expired_amount, ledger_entry_id, idempotency_key,
                    context_fingerprint, auth_key_id, actor_role
                ) VALUES (
                    pg_catalog.gen_random_uuid(),
                    p_organization_id, v_account.id, p_billing_period_id,
                    p_pool_type, 'provisioned', NULL, 'active',
                    0, NULL, p_idempotency_key,
                    v_fp, v_key_id, 'aptlyst_billing'
                );
            EXCEPTION WHEN unique_violation THEN
                GET STACKED DIAGNOSTICS v_constraint = CONSTRAINT_NAME;
                IF v_constraint = 'uq_credit_accounts_org_period_pool' THEN
                    SELECT *
                      INTO v_account
                      FROM public.credit_accounts a
                     WHERE a.organization_id   = p_organization_id
                       AND a.billing_period_id = p_billing_period_id
                       AND a.pool_type         = p_pool_type;
                    IF FOUND THEN
                        RETURN v_account;
                    END IF;
                    RAISE EXCEPTION 'IDEMPOTENCY_SNAPSHOT_RETRY: conflicting account provisioning not visible';
                ELSIF v_constraint = 'uq_credit_lifecycle_org_idempotency' THEN
                    IF EXISTS (
                        SELECT 1
                          FROM public.credit_account_lifecycle_events ev
                         WHERE ev.organization_id = p_organization_id
                           AND ev.idempotency_key = p_idempotency_key
                           AND (
                               ev.billing_period_id IS DISTINCT FROM p_billing_period_id
                               OR ev.pool_type IS DISTINCT FROM p_pool_type
                               OR ev.event_type IS DISTINCT FROM 'provisioned'
                           )
                    ) THEN
                        RAISE EXCEPTION 'Idempotency key conflict: lifecycle key already used for another event';
                    END IF;
                    SELECT *
                      INTO v_account
                      FROM public.credit_accounts a
                     WHERE a.organization_id   = p_organization_id
                       AND a.billing_period_id = p_billing_period_id
                       AND a.pool_type         = p_pool_type;
                    IF FOUND THEN
                        RETURN v_account;
                    END IF;
                    RAISE EXCEPTION 'IDEMPOTENCY_SNAPSHOT_RETRY: conflicting lifecycle key not visible';
                END IF;
                RAISE;
            END;

            RETURN v_account;
        END;
        $$;
        """
    )
    _grant_execute(
        "billing_ledger.provision_credit_account(uuid, uuid, varchar, varchar, uuid, text)",
        ("aptlyst_billing",),
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.grant_trial_credits(
            p_organization_id   uuid,
            p_credit_account_id uuid,
            p_billing_period_id uuid,
            p_pool_type         varchar(32),
            p_amount_credits    bigint,
            p_idempotency_key   varchar(128),
            p_reason            text,
            p_actor_user_id     uuid,
            p_auth_token        text
        )
        RETURNS public.credit_ledger_entries
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_key_id     varchar(32);
            v_account    public.credit_accounts%ROWTYPE;
            v_entry      public.credit_ledger_entries%ROWTYPE;
            v_constraint text;
        BEGIN
            IF p_reason IS NULL OR pg_catalog.length(pg_catalog.btrim(p_reason)) = 0 THEN
                RAISE EXCEPTION 'reason is required for grant_trial_credits';
            END IF;

            v_key_id := billing_ledger._verify_admin_token(
                p_auth_token, 'trial_grant',
                p_organization_id, p_credit_account_id, p_billing_period_id,
                p_pool_type, p_amount_credits, p_idempotency_key,
                NULL, p_reason, p_actor_user_id
            );

            v_account := billing_ledger._lock_period_and_account(
                p_organization_id, p_credit_account_id, p_billing_period_id, p_pool_type
            );

            SELECT *
              INTO v_entry
              FROM public.credit_ledger_entries e
             WHERE e.organization_id = p_organization_id
               AND e.idempotency_key = p_idempotency_key;
            IF FOUND THEN
                RETURN billing_ledger._fetch_idempotent_ledger_replay(
                    p_organization_id, p_credit_account_id, p_billing_period_id,
                    p_pool_type, 'trial_grant', p_amount_credits, p_idempotency_key
                );
            END IF;

            BEGIN
                INSERT INTO public.credit_ledger_entries (
                    id, credit_account_id, organization_id, billing_period_id,
                    pool_type, entry_type, amount_credits, idempotency_key,
                    reason, actor_user_id
                ) VALUES (
                    pg_catalog.gen_random_uuid(),
                    p_credit_account_id, p_organization_id, p_billing_period_id,
                    p_pool_type, 'trial_grant', p_amount_credits, p_idempotency_key,
                    p_reason, p_actor_user_id
                )
                RETURNING * INTO v_entry;
            EXCEPTION WHEN unique_violation THEN
                GET STACKED DIAGNOSTICS v_constraint = CONSTRAINT_NAME;
                IF v_constraint = 'uq_credit_ledger_org_idempotency_key' THEN
                    RETURN billing_ledger._fetch_idempotent_ledger_replay(
                        p_organization_id, p_credit_account_id, p_billing_period_id,
                        p_pool_type, 'trial_grant', p_amount_credits, p_idempotency_key
                    );
                END IF;
                RAISE;
            END;

            RETURN v_entry;
        END;
        $$;
        """
    )
    _grant_execute(
        "billing_ledger.grant_trial_credits("
        "uuid, uuid, uuid, varchar, bigint, varchar, text, uuid, text)",
        ("aptlyst_billing",),
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.grant_renewal_credits(
            p_organization_id   uuid,
            p_credit_account_id uuid,
            p_billing_period_id uuid,
            p_pool_type         varchar(32),
            p_amount_credits    bigint,
            p_idempotency_key   varchar(128),
            p_reason            text,
            p_actor_user_id     uuid,
            p_auth_token        text
        )
        RETURNS public.credit_ledger_entries
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_key_id     varchar(32);
            v_account    public.credit_accounts%ROWTYPE;
            v_entry      public.credit_ledger_entries%ROWTYPE;
            v_constraint text;
        BEGIN
            IF p_reason IS NULL OR pg_catalog.length(pg_catalog.btrim(p_reason)) = 0 THEN
                RAISE EXCEPTION 'reason is required for grant_renewal_credits';
            END IF;

            v_key_id := billing_ledger._verify_admin_token(
                p_auth_token, 'renewal_grant',
                p_organization_id, p_credit_account_id, p_billing_period_id,
                p_pool_type, p_amount_credits, p_idempotency_key,
                NULL, p_reason, p_actor_user_id
            );

            v_account := billing_ledger._lock_period_and_account(
                p_organization_id, p_credit_account_id, p_billing_period_id, p_pool_type
            );

            SELECT *
              INTO v_entry
              FROM public.credit_ledger_entries e
             WHERE e.organization_id = p_organization_id
               AND e.idempotency_key = p_idempotency_key;
            IF FOUND THEN
                RETURN billing_ledger._fetch_idempotent_ledger_replay(
                    p_organization_id, p_credit_account_id, p_billing_period_id,
                    p_pool_type, 'renewal_grant', p_amount_credits, p_idempotency_key
                );
            END IF;

            BEGIN
                INSERT INTO public.credit_ledger_entries (
                    id, credit_account_id, organization_id, billing_period_id,
                    pool_type, entry_type, amount_credits, idempotency_key,
                    reason, actor_user_id
                ) VALUES (
                    pg_catalog.gen_random_uuid(),
                    p_credit_account_id, p_organization_id, p_billing_period_id,
                    p_pool_type, 'renewal_grant', p_amount_credits, p_idempotency_key,
                    p_reason, p_actor_user_id
                )
                RETURNING * INTO v_entry;
            EXCEPTION WHEN unique_violation THEN
                GET STACKED DIAGNOSTICS v_constraint = CONSTRAINT_NAME;
                IF v_constraint = 'uq_credit_ledger_org_idempotency_key' THEN
                    RETURN billing_ledger._fetch_idempotent_ledger_replay(
                        p_organization_id, p_credit_account_id, p_billing_period_id,
                        p_pool_type, 'renewal_grant', p_amount_credits, p_idempotency_key
                    );
                END IF;
                RAISE;
            END;

            RETURN v_entry;
        END;
        $$;
        """
    )
    _grant_execute(
        "billing_ledger.grant_renewal_credits("
        "uuid, uuid, uuid, varchar, bigint, varchar, text, uuid, text)",
        ("aptlyst_billing",),
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.expire_credit_account(
            p_organization_id   uuid,
            p_credit_account_id uuid,
            p_billing_period_id uuid,
            p_pool_type         varchar(32),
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
            v_key_id     varchar(32);
            v_account    public.credit_accounts%ROWTYPE;
            v_available  bigint;
            v_new_status varchar(16);
            v_event_type varchar(32);
            v_entry_id   uuid := NULL;
            v_lifecycle  public.credit_account_lifecycle_events%ROWTYPE;
            v_fp         varchar(64);
            v_constraint text;
        BEGIN
            v_key_id := billing_ledger._verify_admin_token(
                p_auth_token, 'expiry',
                p_organization_id, p_credit_account_id, p_billing_period_id,
                p_pool_type, NULL, p_idempotency_key,
                NULL, NULL, p_actor_user_id
            );

            v_account := billing_ledger._lock_period_and_account(
                p_organization_id, p_credit_account_id, p_billing_period_id, p_pool_type
            );

            -- Idempotent replay check on lifecycle table
            SELECT *
              INTO v_lifecycle
              FROM public.credit_account_lifecycle_events ev
             WHERE ev.organization_id = p_organization_id
               AND ev.idempotency_key = p_idempotency_key;
            IF FOUND THEN
                IF v_lifecycle.credit_account_id IS DISTINCT FROM p_credit_account_id
                   OR v_lifecycle.billing_period_id IS DISTINCT FROM p_billing_period_id
                   OR v_lifecycle.pool_type IS DISTINCT FROM p_pool_type
                   OR v_lifecycle.event_type NOT IN ('expired_to_closing', 'expired_to_closed') THEN
                    RAISE EXCEPTION 'Idempotency key conflict on expiry lifecycle event';
                END IF;
                RETURN v_lifecycle;
            END IF;

            IF v_account.status <> 'active' THEN
                RAISE EXCEPTION 'Only active credit accounts can be expired (got %)', v_account.status;
            END IF;

            -- DB-derived expiry amount (never caller-supplied)
            v_available := v_account.granted_credits
                         - v_account.consumed_credits
                         - v_account.reserved_credits
                         - v_account.expired_credits;

            v_new_status := CASE WHEN v_account.reserved_credits > 0 THEN 'closing' ELSE 'closed' END;
            v_event_type := CASE WHEN v_account.reserved_credits > 0 THEN 'expired_to_closing' ELSE 'expired_to_closed' END;

            BEGIN
                IF v_available > 0 THEN
                    INSERT INTO public.credit_ledger_entries (
                        id, credit_account_id, organization_id, billing_period_id,
                        pool_type, entry_type, amount_credits, idempotency_key,
                        actor_user_id
                    ) VALUES (
                        pg_catalog.gen_random_uuid(),
                        p_credit_account_id, p_organization_id, p_billing_period_id,
                        p_pool_type, 'expiry', v_available, p_idempotency_key,
                        p_actor_user_id
                    )
                    RETURNING id INTO v_entry_id;
                END IF;

                UPDATE public.credit_accounts
                   SET status                 = v_new_status,
                       expired_at             = pg_catalog.now(),
                       expiry_idempotency_key = p_idempotency_key,
                       updated_at             = pg_catalog.now()
                 WHERE id = p_credit_account_id;

                v_fp := billing_ledger._sha256_hex(
                    v_event_type || '|'
                    || p_organization_id::text || '|'
                    || p_credit_account_id::text || '|'
                    || p_billing_period_id::text || '|'
                    || p_pool_type || '|'
                    || v_available::text || '|'
                    || p_actor_user_id::text || '|'
                    || p_idempotency_key
                );

                INSERT INTO public.credit_account_lifecycle_events (
                    id, organization_id, credit_account_id, billing_period_id,
                    pool_type, event_type, previous_status, new_status,
                    expired_amount, ledger_entry_id, idempotency_key,
                    context_fingerprint, auth_key_id, actor_role
                ) VALUES (
                    pg_catalog.gen_random_uuid(),
                    p_organization_id, p_credit_account_id, p_billing_period_id,
                    p_pool_type, v_event_type, 'active', v_new_status,
                    v_available, v_entry_id, p_idempotency_key,
                    v_fp, v_key_id, 'aptlyst_billing'
                )
                RETURNING * INTO v_lifecycle;
            EXCEPTION WHEN unique_violation THEN
                GET STACKED DIAGNOSTICS v_constraint = CONSTRAINT_NAME;
                IF v_constraint IN (
                    'uq_credit_lifecycle_org_idempotency',
                    'uq_credit_ledger_org_idempotency_key'
                ) THEN
                    SELECT *
                      INTO v_lifecycle
                      FROM public.credit_account_lifecycle_events ev
                     WHERE ev.organization_id = p_organization_id
                       AND ev.idempotency_key = p_idempotency_key;
                    IF FOUND THEN
                        IF v_lifecycle.credit_account_id IS DISTINCT FROM p_credit_account_id
                           OR v_lifecycle.billing_period_id IS DISTINCT FROM p_billing_period_id
                           OR v_lifecycle.pool_type IS DISTINCT FROM p_pool_type
                           OR v_lifecycle.event_type NOT IN ('expired_to_closing', 'expired_to_closed') THEN
                            RAISE EXCEPTION 'Idempotency key conflict on expiry lifecycle event';
                        END IF;
                        RETURN v_lifecycle;
                    END IF;
                    RAISE EXCEPTION 'IDEMPOTENCY_SNAPSHOT_RETRY: conflicting expiry event not visible';
                END IF;
                RAISE;
            END;

            RETURN v_lifecycle;
        END;
        $$;
        """
    )
    _grant_execute(
        "billing_ledger.expire_credit_account(uuid, uuid, uuid, varchar, varchar, uuid, text)",
        ("aptlyst_billing",),
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.reverse_ledger_entry(
            p_organization_id   uuid,
            p_credit_account_id uuid,
            p_billing_period_id uuid,
            p_pool_type         varchar(32),
            p_reverses_entry_id uuid,
            p_idempotency_key   varchar(128),
            p_reason            text,
            p_actor_user_id     uuid,
            p_auth_token        text
        )
        RETURNS public.credit_ledger_entries
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_key_id     varchar(32);
            v_account    public.credit_accounts%ROWTYPE;
            v_target_amt bigint;
            v_entry      public.credit_ledger_entries%ROWTYPE;
            v_constraint text;
        BEGIN
            IF p_reason IS NULL OR pg_catalog.length(pg_catalog.btrim(p_reason)) = 0 THEN
                RAISE EXCEPTION 'reason is required for reverse_ledger_entry';
            END IF;

            v_key_id := billing_ledger._verify_admin_token(
                p_auth_token, 'reversal',
                p_organization_id, p_credit_account_id, p_billing_period_id,
                p_pool_type, NULL, p_idempotency_key,
                p_reverses_entry_id, p_reason, p_actor_user_id
            );

            v_account := billing_ledger._lock_period_and_account(
                p_organization_id, p_credit_account_id, p_billing_period_id, p_pool_type
            );

            SELECT *
              INTO v_entry
              FROM public.credit_ledger_entries e
             WHERE e.organization_id = p_organization_id
               AND e.idempotency_key = p_idempotency_key;
            IF FOUND THEN
                IF v_entry.reverses_entry_id IS DISTINCT FROM p_reverses_entry_id THEN
                    RAISE EXCEPTION 'Idempotency key conflict: reverses_entry_id mismatch';
                END IF;
                RETURN billing_ledger._fetch_idempotent_ledger_replay(
                    p_organization_id, p_credit_account_id, p_billing_period_id,
                    p_pool_type, 'reversal', NULL, p_idempotency_key
                );
            END IF;

            -- DB-derived full reversal amount from target entry (never caller-supplied)
            SELECT e.amount_credits
              INTO v_target_amt
              FROM public.credit_ledger_entries e
             WHERE e.id                = p_reverses_entry_id
               AND e.credit_account_id = p_credit_account_id
               AND e.organization_id   = p_organization_id
               AND e.billing_period_id = p_billing_period_id
               AND e.pool_type         = p_pool_type;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'Reversal target entry not found for account identity';
            END IF;

            BEGIN
                INSERT INTO public.credit_ledger_entries (
                    id, credit_account_id, organization_id, billing_period_id,
                    pool_type, entry_type, amount_credits, idempotency_key,
                    reverses_entry_id, reason, actor_user_id
                ) VALUES (
                    pg_catalog.gen_random_uuid(),
                    p_credit_account_id, p_organization_id, p_billing_period_id,
                    p_pool_type, 'reversal', v_target_amt, p_idempotency_key,
                    p_reverses_entry_id, p_reason, p_actor_user_id
                )
                RETURNING * INTO v_entry;
            EXCEPTION WHEN unique_violation THEN
                GET STACKED DIAGNOSTICS v_constraint = CONSTRAINT_NAME;
                IF v_constraint = 'uq_credit_ledger_org_idempotency_key' THEN
                    v_entry := billing_ledger._fetch_idempotent_ledger_replay(
                        p_organization_id, p_credit_account_id, p_billing_period_id,
                        p_pool_type, 'reversal', NULL, p_idempotency_key
                    );
                    IF v_entry.reverses_entry_id IS DISTINCT FROM p_reverses_entry_id THEN
                        RAISE EXCEPTION 'Idempotency key conflict: reverses_entry_id mismatch';
                    END IF;
                    RETURN v_entry;
                END IF;
                RAISE;
            END;

            RETURN v_entry;
        END;
        $$;
        """
    )
    _grant_execute(
        "billing_ledger.reverse_ledger_entry("
        "uuid, uuid, uuid, varchar, uuid, varchar, text, uuid, text)",
        ("aptlyst_billing",),
    )

    # ------------------------------------------------------------------
    # 10. Read RPCs (10–11) — EXECUTE granted to aptlyst_app & aptlyst_billing
    # ------------------------------------------------------------------
    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.list_credit_ledger_entries(
            p_organization_id   uuid,
            p_credit_account_id uuid,
            p_billing_period_id uuid,
            p_pool_type         varchar(32),
            p_limit             integer,
            p_offset            integer,
            p_auth_token        text
        )
        RETURNS SETOF public.credit_ledger_entries
        LANGUAGE plpgsql
        VOLATILE
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        BEGIN
            PERFORM billing_ledger._verify_read_token(
                p_auth_token, 'list_ledger',
                p_organization_id, p_credit_account_id, p_billing_period_id,
                p_pool_type, p_limit, p_offset
            );

            RETURN QUERY
            SELECT e.*
              FROM public.credit_ledger_entries e
             WHERE e.organization_id   = p_organization_id
               AND e.credit_account_id = p_credit_account_id
               AND e.billing_period_id = p_billing_period_id
               AND e.pool_type         = p_pool_type
             ORDER BY e.created_at ASC, e.id ASC
             LIMIT p_limit OFFSET p_offset;
        END;
        $$;
        """
    )
    _grant_execute(
        "billing_ledger.list_credit_ledger_entries(uuid, uuid, uuid, varchar, integer, integer, text)",
        ("aptlyst_app", "aptlyst_billing"),
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.list_credit_lifecycle_events(
            p_organization_id   uuid,
            p_credit_account_id uuid,
            p_billing_period_id uuid,
            p_pool_type         varchar(32),
            p_limit             integer,
            p_offset            integer,
            p_auth_token        text
        )
        RETURNS SETOF public.credit_account_lifecycle_events
        LANGUAGE plpgsql
        VOLATILE
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        BEGIN
            PERFORM billing_ledger._verify_read_token(
                p_auth_token, 'list_lifecycle',
                p_organization_id, p_credit_account_id, p_billing_period_id,
                p_pool_type, p_limit, p_offset
            );

            RETURN QUERY
            SELECT ev.*
              FROM public.credit_account_lifecycle_events ev
             WHERE ev.organization_id   = p_organization_id
               AND ev.credit_account_id = p_credit_account_id
               AND ev.billing_period_id = p_billing_period_id
               AND ev.pool_type         = p_pool_type
             ORDER BY ev.created_at ASC, ev.id ASC
             LIMIT p_limit OFFSET p_offset;
        END;
        $$;
        """
    )
    _grant_execute(
        "billing_ledger.list_credit_lifecycle_events(uuid, uuid, uuid, varchar, integer, integer, text)",
        ("aptlyst_app", "aptlyst_billing"),
    )


def downgrade() -> None:
    # Drop the 11 approved RPCs
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger.list_credit_lifecycle_events("
        "uuid, uuid, uuid, varchar, integer, integer, text)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger.list_credit_ledger_entries("
        "uuid, uuid, uuid, varchar, integer, integer, text)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger.reverse_ledger_entry("
        "uuid, uuid, uuid, varchar, uuid, varchar, text, uuid, text)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger.expire_credit_account("
        "uuid, uuid, uuid, varchar, varchar, uuid, text)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger.grant_renewal_credits("
        "uuid, uuid, uuid, varchar, bigint, varchar, text, uuid, text)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger.grant_trial_credits("
        "uuid, uuid, uuid, varchar, bigint, varchar, text, uuid, text)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger.provision_credit_account("
        "uuid, uuid, varchar, varchar, uuid, text)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger.record_overrun("
        "uuid, uuid, uuid, varchar, bigint, varchar, uuid, varchar, varchar, varchar, text)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger.release_credits("
        "uuid, uuid, uuid, varchar, bigint, varchar, uuid, varchar, varchar, varchar, text)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger.consume_credits("
        "uuid, uuid, uuid, varchar, bigint, varchar, uuid, varchar, varchar, varchar, text)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger.reserve_credits("
        "uuid, uuid, uuid, varchar, bigint, varchar, uuid, varchar, varchar, varchar, text)"
    )

    # Drop internal helpers
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger._fetch_idempotent_ledger_replay("
        "uuid, uuid, uuid, varchar, varchar, bigint, varchar)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger._maybe_finalize_closing_account("
        "public.credit_accounts, varchar, varchar, varchar)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger._lock_period_and_account(uuid, uuid, uuid, varchar)"
    )

    # Drop new triggers and trigger functions (foundation triggers remain intact)
    op.execute("DROP TRIGGER IF EXISTS trg_credit_ledger_apply_balance ON public.credit_ledger_entries")
    op.execute("DROP TRIGGER IF EXISTS trg_credit_ledger_validate_insert ON public.credit_ledger_entries")
    op.execute("DROP FUNCTION IF EXISTS billing_ledger.apply_ledger_entry_to_account()")
    op.execute("DROP FUNCTION IF EXISTS billing_ledger.validate_ledger_entry_insert()")

    # Drop HMAC verifier and parsing helpers
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger._verify_read_token("
        "text, text, uuid, uuid, uuid, varchar, integer, integer)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger._verify_admin_token("
        "text, text, uuid, uuid, uuid, varchar, bigint, varchar, uuid, text, uuid)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger._verify_runtime_token("
        "text, text, uuid, uuid, uuid, varchar, bigint, varchar, uuid, varchar, varchar, varchar)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS billing_ledger._verify_token_envelope(text, text, text, integer)"
    )
    op.execute("DROP FUNCTION IF EXISTS billing_ledger._assert_bigint_claim(text, bigint, boolean, text)")
    op.execute("DROP FUNCTION IF EXISTS billing_ledger._assert_b64url_text_claim(text, text, boolean, text)")
    op.execute("DROP FUNCTION IF EXISTS billing_ledger._assert_uuid_claim(text, uuid, boolean, text)")
    op.execute("DROP FUNCTION IF EXISTS billing_ledger._b64url_decode_utf8_strict(text)")
    op.execute("DROP FUNCTION IF EXISTS billing_ledger._b64url_decode_strict(text)")
    op.execute("DROP FUNCTION IF EXISTS billing_ledger._constant_time_equal_bytes(bytea, bytea)")
    op.execute("DROP FUNCTION IF EXISTS billing_ledger._hmac_sha256_bytes(bytea, bytea)")
    op.execute("DROP FUNCTION IF EXISTS billing_ledger._sha256_hex(text)")

    # Drop HMAC key table and revoke schema/table grants and RLS policies added by this migration
    # (never drop pgcrypto, shared schemas, or custom roles)
    op.execute("DROP TABLE IF EXISTS billing_ledger.hmac_keys")
    op.execute(
        "DROP POLICY IF EXISTS aptlyst_migrator_lock_billing_periods "
        "ON public.organization_billing_periods"
    )
    op.execute(
        "DROP POLICY IF EXISTS aptlyst_migrator_select_billing_periods "
        "ON public.organization_billing_periods"
    )
    op.execute(
        "REVOKE SELECT (id, organization_id), UPDATE (id) "
        "ON public.organization_billing_periods FROM aptlyst_migrator"
    )
    op.execute("REVOKE USAGE ON SCHEMA billing_ledger FROM aptlyst_app")
    op.execute("REVOKE USAGE ON SCHEMA billing_ledger FROM aptlyst_billing")
