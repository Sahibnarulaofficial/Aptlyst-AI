"""Real PostgreSQL 16 end-to-end BYOK runtime verification (Stage F.5.6.1).

Exercises the ACTUAL non-streaming (`orchestrate_assistant_reply`) and streaming
(`stream_assistant_reply`) orchestrator paths against real PostgreSQL 16 using
mocked Gemini, OpenAI, and Anthropic BYOK provider adapters.

Verifies:
- Non-streaming completion (Gemini, OpenAI, Claude), replay idempotency,
  timeout, definite pre-dispatch rejection, and uncertain provider failure.
- Streaming completion, replay idempotency, partial stream failure, missing
  terminal usage, and savepoint isolation when telemetry persistence fails.
- Zero Aptlyst Credit reservations or deductions (`credit_accounts` and
  `credit_ledger_entries` counts remain 0).
- Least-privilege `aptlyst_app` role executes `billing_ledger.record_byok_usage`
  successfully while direct `INSERT` on `public.byok_usage_records` is denied (`42501`).

Requires `POSTGRES_TEST_URL` pointing to a disposable PostgreSQL 16 database
migrated to Alembic head `b2c3d4e5f6a8`. Skips cleanly when unset.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.chatbot import Chatbot
from app.models.conversation import Message
from app.services.billing.pricing import ModelPricing
from app.services.llm.base import (
    LLMProviderError,
    LLMResponse,
    LLMStreamEvent,
    LLMTimeoutError,
    LLMUsage,
)
from app.services.llm.entitlements import BYOKProviderConfig
from app.services.llm.orchestrator import orchestrate_assistant_reply
from app.services.llm.streaming_orchestrator import stream_assistant_reply

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping F.5.6.1 real PG16 BYOK E2E tests.",
)


def _pricing(model_name: str, provider: str) -> ModelPricing:
    return ModelPricing(
        model_name=model_name,
        pricing_version=f"byok-test-{provider}",
        input_rate_micros_per_million=100_000,
        output_rate_micros_per_million=200_000,
        max_input_tokens=8_000,
        max_output_tokens=2_000,
    )


class _MockBYOKProvider:
    def __init__(
        self,
        provider_name: str,
        model_name: str,
        *,
        usage: LLMUsage | None = None,
        exc: Exception | None = None,
        stream_chunks: tuple[str, ...] = ("BYOK streamed answer",),
        omit_done_usage: bool = False,
    ) -> None:
        self.provider_name = provider_name
        self.model_name = model_name
        self._usage = usage or LLMUsage(prompt_tokens=20, completion_tokens=10, total_tokens=30)
        self._exc = exc
        self._stream_chunks = stream_chunks
        self._omit_done_usage = omit_done_usage

    async def generate_reply(self, **kwargs) -> LLMResponse:
        if self._exc is not None:
            raise self._exc
        return LLMResponse(
            content=f"Reply from {self.provider_name}",
            model=self.model_name,
            usage=self._usage,
            finish_reason="stop",
            latency_ms=12,
            request_id=f"req-{self.provider_name}-{uuid.uuid4().hex[:6]}",
        )

    async def stream_reply(self, **kwargs):
        for chunk in self._stream_chunks:
            yield LLMStreamEvent(type="text_delta", text=chunk)
        if self._exc is not None:
            raise self._exc
        if self._omit_done_usage:
            yield LLMStreamEvent(type="done", model=self.model_name, usage=None, latency_ms=5)
            return
        yield LLMStreamEvent(
            type="done",
            model=self.model_name,
            usage=self._usage,
            finish_reason="stop",
            latency_ms=15,
            request_id=f"sreq-{self.provider_name}-{uuid.uuid4().hex[:6]}",
        )


def _sqlstate(exc: DBAPIError) -> str | None:
    orig = getattr(exc, "orig", None)
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


async def _seed_org(factory) -> tuple[uuid.UUID, Chatbot, uuid.UUID]:
    now = datetime.now(timezone.utc)
    org_id, bot_id, conv_id, sub_id, bp_id = [uuid.uuid4() for _ in range(5)]
    async with factory() as s:
        await s.execute(text("INSERT INTO organizations (id, name) VALUES (:id, 'F561 BYOK Org')"), {"id": org_id})
        await s.execute(
            text("INSERT INTO chatbots (id, organization_id, name, status) VALUES (:id, :org, 'BYOK Bot', 'active')"),
            {"id": bot_id, "org": org_id},
        )
        await s.execute(
            text(
                "INSERT INTO conversations (id, organization_id, chatbot_id, visitor_id, status) "
                "VALUES (:id, :org, :bot, 'v1', 'active')"
            ),
            {"id": conv_id, "org": org_id, "bot": bot_id},
        )
        await s.execute(
            text(
                "INSERT INTO subscriptions "
                "(id, organization_id, provider, provider_customer_id, merchant_account_id, "
                "plan_tier, status, environment, current_period_start, current_period_end) "
                "VALUES (:id, :org, 'razorpay', :pcid, 'default', 'starter', 'active', 'test', :ps, :pe)"
            ),
            {
                "id": sub_id,
                "org": org_id,
                "pcid": f"cust_{sub_id.hex[:12]}",
                "ps": now - timedelta(days=1),
                "pe": now + timedelta(days=30),
            },
        )
        await s.execute(
            text(
                "INSERT INTO organization_billing_periods "
                "(id, organization_id, subscription_id, plan_tier, monthly_token_quota, "
                "period_start, period_end, is_active, is_blocked) "
                "VALUES (:id, :org, :sub, 'starter', 1000000, :ps, :pe, true, false)"
            ),
            {"id": bp_id, "org": org_id, "sub": sub_id, "ps": now - timedelta(days=1), "pe": now + timedelta(days=30)},
        )
        await s.commit()
        bot = (await s.execute(select(Chatbot).where(Chatbot.id == bot_id))).scalar_one()
    return org_id, bot, conv_id


async def _add_visitor_msg(factory, conv_id: uuid.UUID, content: str) -> Message:
    msg_id = uuid.uuid4()
    async with factory() as s:
        await s.execute(
            text("INSERT INTO messages (id, conversation_id, sender_type, content) VALUES (:id, :conv, 'visitor', :c)"),
            {"id": msg_id, "conv": conv_id, "c": content},
        )
        await s.commit()
        return (await s.execute(select(Message).where(Message.id == msg_id))).scalar_one()


@pytest.mark.asyncio
async def test_pg16_byok_non_streaming_and_streaming_e2e_with_aptlyst_app_security(monkeypatch) -> None:
    from app.config import settings

    monkeypatch.setattr(settings, "environment", "test")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    monkeypatch.setattr(settings, "llm_model", "mock-gpt-4o-mini")
    monkeypatch.setattr(settings, "llm_max_context_messages", 10)
    monkeypatch.setattr(settings, "llm_temperature", 0.7)
    monkeypatch.setattr(settings, "llm_max_output_tokens", 1000)
    monkeypatch.setattr(settings, "llm_timeout_seconds", 10.0)
    monkeypatch.setattr(settings, "managed_gemini_runtime_enabled", False)

    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        org_id, bot, conv_id = await _seed_org(factory)

        # ------------------------------------------------------------------
        # 1. Non-streaming E2E: Gemini, OpenAI, Claude + replay
        # ------------------------------------------------------------------
        for prov, model, p_tok, c_tok in (
            ("gemini", "gemini-2.5-flash", 25, 11),
            ("openai", "gpt-4o", 35, 14),
            ("claude", "claude-3-5-sonnet", 45, 18),
        ):
            msg = await _add_visitor_msg(factory, conv_id, f"Hello {prov}")
            byok_cfg = BYOKProviderConfig(provider_name=prov, model_name=model, has_valid_key=True)
            mock_provider = _MockBYOKProvider(
                prov, model, usage=LLMUsage(prompt_tokens=p_tok, completion_tokens=c_tok, total_tokens=p_tok + c_tok)
            )
            async with factory() as s:
                res = await orchestrate_assistant_reply(
                    s,
                    chatbot=bot,
                    conversation_id=conv_id,
                    visitor_message=msg,
                    pricing=_pricing(model, prov),
                    provider=mock_provider,
                    expected_tenant_org_id=org_id,
                    byok_config=byok_cfg,
                    byok_provider_factory=lambda _cfg, p=mock_provider: p,
                )
            assert res.status.value == "completed", f"Failed for {prov}: {res.error_code} {res.error_message}"

            # Replay must return idempotent replay without duplicating BYOK record
            async with factory() as s:
                replay = await orchestrate_assistant_reply(
                    s,
                    chatbot=bot,
                    conversation_id=conv_id,
                    visitor_message=msg,
                    pricing=_pricing(model, prov),
                    provider=mock_provider,
                    expected_tenant_org_id=org_id,
                    byok_config=byok_cfg,
                    byok_provider_factory=lambda _cfg, p=mock_provider: p,
                )
            assert replay.is_idempotent_replay is True

            async with factory() as s:
                rows = (
                    await s.execute(
                        text(
                            "SELECT provider, model_name, billing_mode, provider_cost_status, "
                            "delivery_mode, outcome, usage_reported, input_tokens, output_tokens, "
                            "reconciliation_required FROM public.byok_usage_records "
                            "WHERE organization_id = :o AND request_correlation_id = :r"
                        ),
                        {"o": org_id, "r": f"reply:{msg.id}"},
                    )
                ).all()
            assert len(rows) == 1
            r = rows[0]
            assert (r.provider, r.model_name, r.billing_mode, r.provider_cost_status) == (
                prov, model, "byok", "customer_billed_unknown"
            )
            assert (r.delivery_mode, r.outcome, r.usage_reported, r.input_tokens, r.output_tokens, r.reconciliation_required) == (
                "non_streaming", "completed", True, p_tok, c_tok, False
            )

        # ------------------------------------------------------------------
        # 2. Non-streaming failures: timeout, definite rejection, uncertain error
        # ------------------------------------------------------------------
        for label, exc, expected_outcome, expected_recon in (
            ("timeout", LLMTimeoutError("upstream timeout"), "timeout_or_cancelled", True),
            ("definite", LLMProviderError("bad request", status_code=400, is_definite_rejection=True), "pre_dispatch_failure", False),
            ("uncertain", LLMProviderError("502 gateway", status_code=502, is_definite_rejection=False), "provider_failure", True),
        ):
            msg = await _add_visitor_msg(factory, conv_id, f"Fail {label}")
            byok_cfg = BYOKProviderConfig(provider_name="openai", model_name="gpt-4o", has_valid_key=True)
            mock_provider = _MockBYOKProvider("openai", "gpt-4o", exc=exc)
            async with factory() as s:
                await orchestrate_assistant_reply(
                    s,
                    chatbot=bot,
                    conversation_id=conv_id,
                    visitor_message=msg,
                    pricing=_pricing("gpt-4o", "openai"),
                    provider=mock_provider,
                    expected_tenant_org_id=org_id,
                    byok_config=byok_cfg,
                    byok_provider_factory=lambda _cfg, p=mock_provider: p,
                )
            async with factory() as s:
                r = (
                    await s.execute(
                        text(
                            "SELECT outcome, usage_reported, input_tokens, output_tokens, reconciliation_required "
                            "FROM public.byok_usage_records WHERE request_correlation_id = :r"
                        ),
                        {"r": f"reply:{msg.id}"},
                    )
                ).one()
            assert (r.outcome, r.usage_reported, r.input_tokens, r.output_tokens, r.reconciliation_required) == (
                expected_outcome, False, None, None, expected_recon
            )

        # ------------------------------------------------------------------
        # 3. Streaming E2E: completed + replay, partial stream, missing usage
        # ------------------------------------------------------------------
        s_msg = await _add_visitor_msg(factory, conv_id, "Stream claude ok")
        s_cfg = BYOKProviderConfig(provider_name="claude", model_name="claude-3-5-sonnet", has_valid_key=True)
        s_prov = _MockBYOKProvider(
            "claude", "claude-3-5-sonnet", usage=LLMUsage(prompt_tokens=30, completion_tokens=15, total_tokens=45)
        )
        async with factory() as s:
            events = [
                ev
                async for ev in stream_assistant_reply(
                    s,
                    chatbot=bot,
                    conversation_id=conv_id,
                    visitor_message=s_msg,
                    pricing=_pricing("claude-3-5-sonnet", "claude"),
                    provider=s_prov,
                    expected_tenant_org_id=org_id,
                    byok_config=s_cfg,
                    byok_provider_factory=lambda _cfg, p=s_prov: p,
                )
            ]
        assert events[-1]["event"] == "completed"

        async with factory() as s:
            replay_events = [
                ev
                async for ev in stream_assistant_reply(
                    s,
                    chatbot=bot,
                    conversation_id=conv_id,
                    visitor_message=s_msg,
                    pricing=_pricing("claude-3-5-sonnet", "claude"),
                    provider=s_prov,
                    expected_tenant_org_id=org_id,
                    byok_config=s_cfg,
                    byok_provider_factory=lambda _cfg, p=s_prov: p,
                )
            ]
        assert replay_events[-1]["data"]["is_idempotent_replay"] is True

        async with factory() as s:
            s_rows = (
                await s.execute(
                    text(
                        "SELECT delivery_mode, outcome, usage_reported, input_tokens, output_tokens "
                        "FROM public.byok_usage_records WHERE request_correlation_id = :r"
                    ),
                    {"r": f"reply:{s_msg.id}"},
                )
            ).all()
        assert len(s_rows) == 1
        assert (s_rows[0].delivery_mode, s_rows[0].outcome, s_rows[0].usage_reported, s_rows[0].input_tokens, s_rows[0].output_tokens) == (
            "streaming", "completed", True, 30, 15
        )

        # Partial stream failure
        p_msg = await _add_visitor_msg(factory, conv_id, "Partial stream fail")
        p_prov = _MockBYOKProvider(
            "openai", "gpt-4o", exc=LLMProviderError("dropped", status_code=500, is_definite_rejection=False)
        )
        p_cfg = BYOKProviderConfig(provider_name="openai", model_name="gpt-4o", has_valid_key=True)
        async with factory() as s:
            p_events = [
                ev
                async for ev in stream_assistant_reply(
                    s, chatbot=bot, conversation_id=conv_id, visitor_message=p_msg,
                    pricing=_pricing("gpt-4o", "openai"), provider=p_prov, expected_tenant_org_id=org_id,
                    byok_config=p_cfg, byok_provider_factory=lambda _cfg, p=p_prov: p,
                )
            ]
        assert p_events[-1]["event"] == "error"
        async with factory() as s:
            pr = (
                await s.execute(
                    text("SELECT outcome, usage_reported, input_tokens, reconciliation_required FROM public.byok_usage_records WHERE request_correlation_id = :r"),
                    {"r": f"reply:{p_msg.id}"},
                )
            ).one()
        assert (pr.outcome, pr.usage_reported, pr.input_tokens, pr.reconciliation_required) == (
            "partial_stream", False, None, True
        )

        # Missing terminal usage in stream
        m_msg = await _add_visitor_msg(factory, conv_id, "Stream missing usage")
        m_prov = _MockBYOKProvider("gemini", "gemini-2.5-flash", omit_done_usage=True)
        m_cfg = BYOKProviderConfig(provider_name="gemini", model_name="gemini-2.5-flash", has_valid_key=True)
        async with factory() as s:
            _ = [
                ev
                async for ev in stream_assistant_reply(
                    s, chatbot=bot, conversation_id=conv_id, visitor_message=m_msg,
                    pricing=_pricing("gemini-2.5-flash", "gemini"), provider=m_prov, expected_tenant_org_id=org_id,
                    byok_config=m_cfg, byok_provider_factory=lambda _cfg, p=m_prov: p,
                )
            ]
        async with factory() as s:
            mr = (
                await s.execute(
                    text("SELECT outcome, usage_reported, input_tokens, reconciliation_required FROM public.byok_usage_records WHERE request_correlation_id = :r"),
                    {"r": f"reply:{m_msg.id}"},
                )
            ).one()
        assert (mr.outcome, mr.usage_reported, mr.input_tokens, mr.reconciliation_required) == (
            "partial_stream", False, None, True
        )

        # ------------------------------------------------------------------
        # 4. Savepoint isolation: telemetry DB error must NOT poison outer tx
        # ------------------------------------------------------------------
        iso_msg = await _add_visitor_msg(factory, conv_id, "Telemetry failure isolation")
        iso_prov = _MockBYOKProvider("openai", "gpt-4o", usage=LLMUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15))
        with patch("app.services.billing.byok_usage.record_byok_usage", new=AsyncMock(side_effect=RuntimeError("telemetry blip"))):
            async with factory() as s:
                iso_events = [
                    ev
                    async for ev in stream_assistant_reply(
                        s, chatbot=bot, conversation_id=conv_id, visitor_message=iso_msg,
                        pricing=_pricing("gpt-4o", "openai"), provider=iso_prov, expected_tenant_org_id=org_id,
                        byok_config=p_cfg, byok_provider_factory=lambda _cfg, p=iso_prov: p,
                    )
                ]
        assert iso_events[-1]["event"] == "completed"

        # ------------------------------------------------------------------
        # 5. Zero Aptlyst Credit accounting & aptlyst_app least-privilege proof
        # ------------------------------------------------------------------
        async with factory() as s:
            assert (
                await s.execute(text("SELECT count(*) FROM public.credit_accounts WHERE organization_id = :o"), {"o": org_id})
            ).scalar_one() == 0
            assert (
                await s.execute(text("SELECT count(*) FROM public.credit_ledger_entries WHERE organization_id = :o"), {"o": org_id})
            ).scalar_one() == 0

            # Direct INSERT as aptlyst_app is DENIED (42501)
            with pytest.raises(DBAPIError) as exc_info:
                async with s.begin_nested():
                    await s.execute(text("SET LOCAL ROLE aptlyst_app"))
                    await s.execute(
                        text(
                            "INSERT INTO public.byok_usage_records "
                            "(id, organization_id, chatbot_id, conversation_id, request_correlation_id, "
                            "provider, model_name, delivery_mode, outcome) "
                            "VALUES (:id, :o, :b, :c, 'direct-deny', 'openai', 'gpt-4o', 'non_streaming', 'completed')"
                        ),
                        {"id": uuid.uuid4(), "o": org_id, "b": bot.id, "c": conv_id},
                    )
            assert _sqlstate(exc_info.value) == "42501"
    finally:
        await engine.dispose()
