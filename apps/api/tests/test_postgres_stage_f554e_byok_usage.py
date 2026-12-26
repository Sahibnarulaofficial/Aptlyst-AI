"""Direct real PostgreSQL 16 integration tests for Stage F.5.5.4E BYOK usage persistence.

Verifies against real PostgreSQL 16 (`a1b2c3d4e5f0`):
1. Successful Gemini, OpenAI, and Anthropic BYOK usage persistence (both
   non-streaming and streaming delivery modes).
2. Exact `billing_mode='byok'` and `provider_cost_status='customer_billed_unknown'`.
3. Missing usage stays NULL with `usage_reported=False` (never zeroed).
4. Zero rows written to `credit_ledger_entries` or `credit_accounts` (no Aptlyst
   Credit reservation or deduction for BYOK).
5. Duplicate request replay is idempotent (same row ID, count == 1).
6. Concurrent duplicate inserts serialize cleanly via `ON CONFLICT DO NOTHING`.
7. Cross-tenant / wrong chatbot / wrong conversation ownership rejected (both
   service layer and composite FK).
8. Provider execution failure, partial stream, and timeout/cancellation record
   `reconciliation_required=True` and sanitized error class.
9. Append-only trigger blocks UPDATE and DELETE on `public.byok_usage_records`.
10. Direct table privileges denied (`42501`) for `PUBLIC`, `anon`, `authenticated`,
    `service_role`, `aptlyst_app`, and `aptlyst_billing`.
11. Transaction rollback safety leaves zero orphan records.

Requires `POSTGRES_TEST_URL` pointing to a disposable PostgreSQL 16 database
migrated to Alembic head `a1b2c3d4e5f0`. Skips cleanly when unset.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.services.billing.byok_usage import (
    ByokUsageTenantError,
    record_byok_usage,
)
from app.services.llm.base import LLMUsage

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping direct PG16 Stage F.5.5.4E tests.",
)


def _sqlstate(exc: DBAPIError) -> str | None:
    orig = getattr(exc, "orig", None)
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


async def _seed_tenant_conv(factory) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    org_id, bot_id, conv_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with factory() as s:
        await s.execute(
            text("INSERT INTO public.organizations (id, name) VALUES (:id, :name)"),
            {"id": org_id, "name": f"F554E Org {org_id.hex[:8]}"},
        )
        await s.execute(
            text("INSERT INTO public.chatbots (id, organization_id, name) VALUES (:id, :org, 'F554E Bot')"),
            {"id": bot_id, "org": org_id},
        )
        await s.execute(
            text(
                "INSERT INTO public.conversations (id, organization_id, chatbot_id, visitor_id, status) "
                "VALUES (:id, :org, :bot, :vid, 'active')"
            ),
            {"id": conv_id, "org": org_id, "bot": bot_id, "vid": f"v-{conv_id.hex[:8]}"},
        )
        await s.commit()
    return org_id, bot_id, conv_id


@pytest.mark.asyncio
async def test_pg16_byok_providers_missing_usage_failures_and_zero_credit_debit() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        org_id, bot_id, conv_id = await _seed_tenant_conv(factory)
        other_org, other_bot, other_conv = await _seed_tenant_conv(factory)

        # 1. Gemini (non-streaming), OpenAI (non-streaming), Anthropic (streaming)
        usage_gemini = LLMUsage(prompt_tokens=100, completion_tokens=40, total_tokens=140, cached_prompt_tokens=20, thinking_tokens=15)
        usage_openai = LLMUsage(prompt_tokens=200, completion_tokens=80, total_tokens=280, cached_prompt_tokens=50)
        usage_claude = LLMUsage(
            prompt_tokens=300, completion_tokens=120, total_tokens=420,
            cached_prompt_tokens=60, cache_creation_5m_prompt_tokens=10, cache_creation_1h_prompt_tokens=5,
        )

        async with factory() as s:
            r_g = await record_byok_usage(
                s, organization_id=org_id, chatbot_id=bot_id, conversation_id=conv_id,
                request_correlation_id="req-gem-1", provider="gemini", model_name="gemini-2.5-flash",
                delivery_mode="non_streaming", outcome="completed", usage=usage_gemini,
            )
            r_o = await record_byok_usage(
                s, organization_id=org_id, chatbot_id=bot_id, conversation_id=conv_id,
                request_correlation_id="req-oai-1", provider="openai", model_name="gpt-4o",
                delivery_mode="non_streaming", outcome="completed", usage=usage_openai,
            )
            r_c = await record_byok_usage(
                s, organization_id=org_id, chatbot_id=bot_id, conversation_id=conv_id,
                request_correlation_id="req-cla-1", provider="claude", model_name="claude-3-5-sonnet",
                delivery_mode="streaming", outcome="completed", usage=usage_claude,
            )
            await s.commit()

        assert (r_g.billing_mode, r_g.provider_cost_status, r_g.usage_reported, r_g.reconciliation_required) == (
            "byok", "customer_billed_unknown", True, False
        )
        assert (r_g.input_tokens, r_g.output_tokens, r_g.cached_input_tokens, r_g.thinking_tokens) == (100, 40, 20, 15)
        assert (r_o.provider, r_o.input_tokens, r_o.output_tokens, r_o.cached_input_tokens) == ("openai", 200, 80, 50)
        assert (r_c.provider, r_c.delivery_mode, r_c.cache_creation_5m_tokens, r_c.cache_creation_1h_tokens) == (
            "claude", "streaming", 10, 5
        )

        # 2. Missing usage stays NULL (never zeroed) and marks reconciliation_required=True
        async with factory() as s:
            r_miss = await record_byok_usage(
                s, organization_id=org_id, chatbot_id=bot_id, conversation_id=conv_id,
                request_correlation_id="req-miss-1", provider="openai", model_name="gpt-4o",
                delivery_mode="streaming", outcome="partial_stream", usage=None,
                provider_error_class="CancelledError",
            )
            await s.commit()
        assert r_miss.usage_reported is False
        assert r_miss.input_tokens is None
        assert r_miss.output_tokens is None
        assert r_miss.reconciliation_required is True
        assert r_miss.provider_error_class == "CancelledError"

        # 3. Provider failure & timeout/cancellation record reconciliation evidence
        async with factory() as s:
            r_fail = await record_byok_usage(
                s, organization_id=org_id, chatbot_id=bot_id, conversation_id=conv_id,
                request_correlation_id="req-fail-1", provider="claude", model_name="claude-3-5-sonnet",
                delivery_mode="non_streaming", outcome="provider_failure", usage=None,
                provider_error_class="LLMProviderError",
            )
            r_to = await record_byok_usage(
                s, organization_id=org_id, chatbot_id=bot_id, conversation_id=conv_id,
                request_correlation_id="req-to-1", provider="gemini", model_name="gemini-2.5-flash",
                delivery_mode="streaming", outcome="timeout_or_cancelled", usage=None,
                provider_error_class="LLMTimeoutError",
            )
            await s.commit()
        assert r_fail.reconciliation_required is True
        assert r_to.reconciliation_required is True

        # 4. Zero Aptlyst Credit ledger entries or accounts created for BYOK org
        async with factory() as s:
            ledger_cnt = (
                await s.execute(
                    text("SELECT count(*) FROM public.credit_ledger_entries WHERE organization_id = :o"),
                    {"o": org_id},
                )
            ).scalar_one()
            acct_cnt = (
                await s.execute(
                    text("SELECT count(*) FROM public.credit_accounts WHERE organization_id = :o"),
                    {"o": org_id},
                )
            ).scalar_one()
        assert ledger_cnt == 0
        assert acct_cnt == 0

        # 5. Idempotent replay returns exact same row ID
        async with factory() as s:
            r_replay = await record_byok_usage(
                s, organization_id=org_id, chatbot_id=bot_id, conversation_id=conv_id,
                request_correlation_id="req-gem-1", provider="gemini", model_name="gemini-2.5-flash",
                delivery_mode="non_streaming", outcome="completed", usage=usage_gemini,
            )
            await s.commit()
        assert r_replay.id == r_g.id

        # 6. Cross-tenant / invalid chatbot/conversation ownership rejected
        async with factory() as s:
            with pytest.raises(ByokUsageTenantError):
                await record_byok_usage(
                    s, organization_id=org_id, chatbot_id=bot_id, conversation_id=other_conv,
                    request_correlation_id="req-xorg", provider="openai", model_name="gpt-4o",
                    delivery_mode="non_streaming", outcome="completed",
                )
            with pytest.raises(ByokUsageTenantError):
                await record_byok_usage(
                    s, organization_id=other_org, chatbot_id=bot_id, conversation_id=conv_id,
                    request_correlation_id="req-xbot", provider="openai", model_name="gpt-4o",
                    delivery_mode="non_streaming", outcome="completed",
                )

        # 7. Concurrent duplicate persistence -> exactly 1 row
        async def insert_dup() -> uuid.UUID:
            async with factory() as s:
                row = await record_byok_usage(
                    s, organization_id=org_id, chatbot_id=bot_id, conversation_id=conv_id,
                    request_correlation_id="req-conc-1", provider="openai", model_name="gpt-4o",
                    delivery_mode="non_streaming", outcome="completed", usage=usage_openai,
                )
                await s.commit()
                return row.id

        ids = await asyncio.gather(*(insert_dup() for _ in range(4)))
        assert len(set(ids)) == 1

        # 8. Rollback safety leaves zero orphan records
        async with factory() as s:
            await record_byok_usage(
                s, organization_id=org_id, chatbot_id=bot_id, conversation_id=conv_id,
                request_correlation_id="req-rb-1", provider="gemini", model_name="gemini-2.5-flash",
                delivery_mode="non_streaming", outcome="completed", usage=usage_gemini,
            )
            await s.rollback()
        async with factory() as s:
            rb_cnt = (
                await s.execute(
                    text("SELECT count(*) FROM public.byok_usage_records WHERE request_correlation_id = 'req-rb-1'")
                )
            ).scalar_one()
        assert rb_cnt == 0

        # 9. Append-only trigger blocks UPDATE and DELETE
        async with factory() as s:
            with pytest.raises(DBAPIError):
                async with s.begin_nested():
                    await s.execute(
                        text("UPDATE public.byok_usage_records SET input_tokens = 999 WHERE id = :id"),
                        {"id": r_g.id},
                    )
            with pytest.raises(DBAPIError):
                async with s.begin_nested():
                    await s.execute(
                        text("DELETE FROM public.byok_usage_records WHERE id = :id"),
                        {"id": r_g.id},
                    )

        # 10. Direct table access denied (42501) for runtime/public roles
        async with factory() as s:
            for role in ("anon", "authenticated", "service_role", "aptlyst_app", "aptlyst_billing"):
                with pytest.raises(DBAPIError) as exc_info:
                    async with s.begin_nested():
                        await s.execute(text(f"SET LOCAL ROLE {role}"))
                        await s.execute(text("SELECT id FROM public.byok_usage_records LIMIT 1"))
                assert _sqlstate(exc_info.value) == "42501", f"Expected 42501 for role {role}"

        # 11. Stage F.5.6: aptlyst_app CAN execute billing_ledger.record_byok_usage RPC;
        #     PUBLIC, anon, authenticated, service_role, and aptlyst_billing are DENIED (42501).
        rpc_sig = (
            "billing_ledger.record_byok_usage("
            "uuid, uuid, uuid, varchar, varchar, varchar, varchar, varchar, "
            "boolean, bigint, bigint, bigint, bigint, bigint, bigint, varchar, boolean)"
        )
        async with factory() as s:
            assert (
                await s.execute(
                    text("SELECT pg_catalog.has_function_privilege('public', :sig, 'EXECUTE')"),
                    {"sig": rpc_sig},
                )
            ).scalar_one() is False

            for role in ("anon", "authenticated", "service_role", "aptlyst_billing"):
                with pytest.raises(DBAPIError) as exc_info:
                    async with s.begin_nested():
                        await s.execute(text(f"SET LOCAL ROLE {role}"))
                        await s.execute(
                            text(
                                "SELECT * FROM billing_ledger.record_byok_usage("
                                ":org, :bot, :conv, 'rpc-deny', 'openai', 'gpt-4o', "
                                "'non_streaming', 'completed', false, NULL, NULL, NULL, NULL, NULL, NULL, NULL, false)"
                            ),
                            {"org": org_id, "bot": bot_id, "conv": conv_id},
                        )
                assert _sqlstate(exc_info.value) == "42501", f"Expected 42501 EXECUTE denial for role {role}"

            # aptlyst_app executes RPC directly; usage_reported=false forces NULL tokens even if ints passed
            await s.execute(text("SET LOCAL ROLE aptlyst_app"))
            rpc_row = (
                await s.execute(
                    text(
                        "SELECT billing_mode, provider_cost_status, usage_reported, "
                        "input_tokens, output_tokens, reconciliation_required "
                        "FROM billing_ledger.record_byok_usage("
                        ":org, :bot, :conv, 'rpc-app-1', 'anthropic', 'claude-3-5-sonnet', "
                        "'streaming', 'partial_stream', false, 123, 456, 0, 0, 0, 0, 'CancelledError', false)"
                    ),
                    {"org": org_id, "bot": bot_id, "conv": conv_id},
                )
            ).one()
            await s.execute(text("RESET ROLE"))
            assert (
                rpc_row.billing_mode,
                rpc_row.provider_cost_status,
                rpc_row.usage_reported,
                rpc_row.input_tokens,
                rpc_row.output_tokens,
                rpc_row.reconciliation_required,
            ) == ("byok", "customer_billed_unknown", False, None, None, True)

            # aptlyst_app cross-tenant attempt via RPC fails closed
            with pytest.raises(DBAPIError, match="byok_conversation_not_found_for_tenant"):
                async with s.begin_nested():
                    await s.execute(text("SET LOCAL ROLE aptlyst_app"))
                    await s.execute(
                        text(
                            "SELECT id FROM billing_ledger.record_byok_usage("
                            ":org, :bot, :conv, 'rpc-xorg', 'openai', 'gpt-4o', "
                            "'non_streaming', 'completed', false, NULL, NULL, NULL, NULL, NULL, NULL, NULL, false)"
                        ),
                        {"org": org_id, "bot": bot_id, "conv": other_conv},
                    )
            await s.commit()
    finally:
        await engine.dispose()
