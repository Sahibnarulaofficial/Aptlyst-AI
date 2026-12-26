"""Add SECURITY DEFINER BYOK usage persistence RPC for aptlyst_app (Stage F.5.6).

Revision ID: b2c3d4e5f6a8
Revises: a1b2c3d4e5f0
Create Date: 2026-12-26 20:00:00.000000+00:00

Closes the least-privilege runtime write gap identified in the Stage F.5.5
consolidated audit:
- `public.byok_usage_records` remains strictly default-deny (zero direct
  SELECT/INSERT/UPDATE/DELETE grants to PUBLIC, anon, authenticated,
  service_role, aptlyst_app, or aptlyst_billing).
- Grants column-level `SELECT (id, organization_id, chatbot_id)` on
  `public.conversations` and `SELECT, INSERT` on `public.byok_usage_records`
  to `aptlyst_migrator` ONLY, with scoped RLS policies matching the
  established `f9a0b1c2d3e8` / `e4f5a6b7c8d3` / `f5a6b7c8d9e4` pattern.
- Adds `billing_ledger.record_byok_usage(...)` owned by `aptlyst_migrator`,
  `SECURITY DEFINER`, `SET search_path = ''`, executable ONLY by `aptlyst_app`.
- Validates tenant ownership, forces `billing_mode='byok'` and
  `provider_cost_status='customer_billed_unknown'`, forces NULL token counts
  when `usage_reported` is false, preserves append-only semantics, and never
  touches Aptlyst Credit ledger tables.
"""

from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "b2c3d4e5f6a8"
down_revision: Union[str, None] = "a1b2c3d4e5f0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_FUNC_SIG = (
    "billing_ledger.record_byok_usage("
    "uuid, uuid, uuid, varchar, varchar, varchar, varchar, varchar, "
    "boolean, bigint, bigint, bigint, bigint, bigint, bigint, varchar, boolean)"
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
    # 1. Least-privilege grants & scoped RLS policies for aptlyst_migrator only
    op.execute(
        "GRANT SELECT (id, organization_id, chatbot_id) "
        "ON public.conversations TO aptlyst_migrator"
    )
    op.execute(
        """
        CREATE POLICY aptlyst_migrator_select_conversations
            ON public.conversations
            FOR SELECT
            TO aptlyst_migrator
            USING (true);
        """
    )

    op.execute(
        "GRANT SELECT, INSERT ON public.byok_usage_records TO aptlyst_migrator"
    )
    op.execute(
        """
        CREATE POLICY aptlyst_migrator_select_byok_usage
            ON public.byok_usage_records
            FOR SELECT
            TO aptlyst_migrator
            USING (true);
        """
    )
    op.execute(
        """
        CREATE POLICY aptlyst_migrator_insert_byok_usage
            ON public.byok_usage_records
            FOR INSERT
            TO aptlyst_migrator
            WITH CHECK (true);
        """
    )

    # 2. SECURITY DEFINER RPC executable ONLY by aptlyst_app
    op.execute(
        """
        CREATE OR REPLACE FUNCTION billing_ledger.record_byok_usage(
            p_organization_id          uuid,
            p_chatbot_id               uuid,
            p_conversation_id          uuid,
            p_request_correlation_id   varchar(128),
            p_provider                 varchar(32),
            p_model_name               varchar(128),
            p_delivery_mode            varchar(16),
            p_outcome                  varchar(40),
            p_usage_reported           boolean,
            p_input_tokens             bigint,
            p_output_tokens            bigint,
            p_cached_input_tokens      bigint,
            p_thinking_tokens          bigint,
            p_cache_creation_5m_tokens bigint,
            p_cache_creation_1h_tokens bigint,
            p_provider_error_class     varchar(64),
            p_reconciliation_required  boolean
        )
        RETURNS public.byok_usage_records
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = ''
        AS $$
        DECLARE
            v_provider   text;
            v_model      text;
            v_req        text;
            v_delivery   text;
            v_outcome    text;
            v_err_class  text;
            v_reported   boolean;
            v_in_tok     bigint;
            v_out_tok    bigint;
            v_cached_tok bigint;
            v_think_tok  bigint;
            v_c5m_tok    bigint;
            v_c1h_tok    bigint;
            v_recon      boolean;
            v_row        public.byok_usage_records%ROWTYPE;
        BEGIN
            IF p_organization_id IS NULL OR p_chatbot_id IS NULL OR p_conversation_id IS NULL THEN
                RAISE EXCEPTION 'Required tenant UUID arguments must not be null';
            END IF;

            v_provider := pg_catalog.lower(pg_catalog.btrim(p_provider));
            IF v_provider = 'anthropic' THEN
                v_provider := 'claude';
            ELSIF v_provider IN ('google', 'google_gemini') THEN
                v_provider := 'gemini';
            END IF;
            IF v_provider IS NULL OR v_provider NOT IN ('gemini', 'openai', 'claude') THEN
                RAISE EXCEPTION 'Unsupported BYOK provider';
            END IF;

            v_model := pg_catalog.btrim(p_model_name);
            IF v_model IS NULL OR pg_catalog.length(v_model) = 0 THEN
                RAISE EXCEPTION 'model_name must be non-empty';
            END IF;

            v_req := pg_catalog.btrim(p_request_correlation_id);
            IF v_req IS NULL OR pg_catalog.length(v_req) = 0 THEN
                RAISE EXCEPTION 'request_correlation_id must be non-empty';
            END IF;

            v_delivery := pg_catalog.lower(pg_catalog.btrim(p_delivery_mode));
            IF v_delivery IS NULL OR v_delivery NOT IN ('non_streaming', 'streaming') THEN
                RAISE EXCEPTION 'Unsupported delivery_mode';
            END IF;

            v_outcome := pg_catalog.lower(pg_catalog.btrim(p_outcome));
            IF v_outcome IS NULL OR v_outcome NOT IN (
                'completed', 'pre_dispatch_failure', 'provider_failure',
                'partial_stream', 'timeout_or_cancelled',
                'usage_missing_or_malformed', 'persistence_failure'
            ) THEN
                RAISE EXCEPTION 'Unsupported BYOK outcome';
            END IF;

            -- Strict tenant ownership verification
            PERFORM 1
              FROM public.conversations c
             WHERE c.id = p_conversation_id
               AND c.chatbot_id = p_chatbot_id
               AND c.organization_id = p_organization_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'byok_conversation_not_found_for_tenant';
            END IF;

            -- Never fabricate zero token counts when usage is missing/unreported
            v_reported := COALESCE(p_usage_reported, false);
            IF v_reported THEN
                v_in_tok := p_input_tokens;
                v_out_tok := p_output_tokens;
                v_cached_tok := p_cached_input_tokens;
                v_think_tok := p_thinking_tokens;
                v_c5m_tok := p_cache_creation_5m_tokens;
                v_c1h_tok := p_cache_creation_1h_tokens;
                IF (v_in_tok IS NOT NULL AND v_in_tok < 0)
                   OR (v_out_tok IS NOT NULL AND v_out_tok < 0)
                   OR (v_cached_tok IS NOT NULL AND v_cached_tok < 0)
                   OR (v_think_tok IS NOT NULL AND v_think_tok < 0)
                   OR (v_c5m_tok IS NOT NULL AND v_c5m_tok < 0)
                   OR (v_c1h_tok IS NOT NULL AND v_c1h_tok < 0) THEN
                    RAISE EXCEPTION 'Token counts must be non-negative';
                END IF;
            ELSE
                v_in_tok := NULL;
                v_out_tok := NULL;
                v_cached_tok := NULL;
                v_think_tok := NULL;
                v_c5m_tok := NULL;
                v_c1h_tok := NULL;
            END IF;

            v_err_class := NULLIF(pg_catalog.left(pg_catalog.btrim(p_provider_error_class), 64), '');
            v_recon := COALESCE(p_reconciliation_required, false)
                       OR v_outcome IN (
                           'provider_failure', 'partial_stream',
                           'timeout_or_cancelled', 'usage_missing_or_malformed',
                           'persistence_failure'
                       )
                       OR (v_outcome = 'completed' AND NOT v_reported);

            INSERT INTO public.byok_usage_records (
                id, organization_id, chatbot_id, conversation_id,
                request_correlation_id, provider, model_name,
                billing_mode, provider_cost_status, delivery_mode, outcome,
                usage_reported, input_tokens, output_tokens,
                cached_input_tokens, thinking_tokens,
                cache_creation_5m_tokens, cache_creation_1h_tokens,
                provider_error_class, reconciliation_required, created_at
            ) VALUES (
                pg_catalog.gen_random_uuid(), p_organization_id, p_chatbot_id, p_conversation_id,
                v_req, v_provider, v_model,
                'byok', 'customer_billed_unknown', v_delivery, v_outcome,
                v_reported, v_in_tok, v_out_tok,
                v_cached_tok, v_think_tok,
                v_c5m_tok, v_c1h_tok,
                v_err_class, v_recon, pg_catalog.clock_timestamp()
            )
            ON CONFLICT (organization_id, request_correlation_id) DO NOTHING;

            SELECT *
              INTO v_row
              FROM public.byok_usage_records b
             WHERE b.organization_id = p_organization_id
               AND b.request_correlation_id = v_req;

            RETURN v_row;
        END;
        $$;
        """
    )

    op.execute(f"ALTER FUNCTION {_FUNC_SIG} OWNER TO aptlyst_migrator")
    _revoke_function_from_known_roles(_FUNC_SIG)
    op.execute(f"GRANT EXECUTE ON FUNCTION {_FUNC_SIG} TO aptlyst_app")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION IF EXISTS {_FUNC_SIG}")
    op.execute(
        "DROP POLICY IF EXISTS aptlyst_migrator_insert_byok_usage "
        "ON public.byok_usage_records"
    )
    op.execute(
        "DROP POLICY IF EXISTS aptlyst_migrator_select_byok_usage "
        "ON public.byok_usage_records"
    )
    op.execute(
        "REVOKE SELECT, INSERT ON public.byok_usage_records FROM aptlyst_migrator"
    )
    op.execute(
        "DROP POLICY IF EXISTS aptlyst_migrator_select_conversations "
        "ON public.conversations"
    )
    op.execute(
        "REVOKE SELECT (id, organization_id, chatbot_id) "
        "ON public.conversations FROM aptlyst_migrator"
    )
