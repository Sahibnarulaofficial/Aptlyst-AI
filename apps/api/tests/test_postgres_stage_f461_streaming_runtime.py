"""Real PostgreSQL 16 concurrency & transaction tests for Stage F.4.6.1 Streaming Runtime.

Requires `POSTGRES_TEST_URL` pointing to a disposable PostgreSQL 16 database
migrated to Alembic head `a0b1c2d3e4f9`. Skips cleanly when unset so offline
runs never touch shared or production databases.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.conversation import Message, MessageSenderType
from app.models.generation import GenerationTaskStatus
from app.services.llm.base import LLMStreamEvent, LLMUsage
from app.services.llm.streaming_orchestrator import stream_assistant_reply

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping isolated PostgreSQL 16 streaming runtime tests.",
)


class _SimpleStreamProvider:
    provider_name = "mock"
    model_name = "mock-gpt-4o-mini"

    def __init__(self, text_chunk: str = "PG16 streamed reply", *, delay: float = 0.0, exc: Exception | None = None):
        self._text = text_chunk
        self._delay = delay
        self._exc = exc
        self.calls = 0

    async def stream_reply(self, **kwargs):
        self.calls += 1
        if self._delay:
            await asyncio.sleep(self._delay)
        yield LLMStreamEvent(type="text_delta", text=self._text)
        if self._exc is not None:
            raise self._exc
        yield LLMStreamEvent(
            type="done",
            model=self.model_name,
            usage=LLMUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            request_id=f"pg16-{uuid.uuid4().hex[:8]}",
            latency_ms=10,
        )


async def _seed_streaming_fixture(session: AsyncSession) -> dict[str, object]:
    from sqlalchemy import select
    from app.models.chatbot import Chatbot

    now = datetime.now(timezone.utc)
    org_id = uuid.uuid4()
    bot_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    bp_id = uuid.uuid4()
    sub_id = uuid.uuid4()
    msg_id = uuid.uuid4()

    await session.execute(text("INSERT INTO organizations (id, name) VALUES (:id, 'F461 Org')"), {"id": org_id})
    await session.execute(
        text("INSERT INTO chatbots (id, organization_id, name, status) VALUES (:id, :org, 'Bot', 'active')"),
        {"id": bot_id, "org": org_id},
    )
    await session.execute(
        text(
            "INSERT INTO conversations (id, organization_id, chatbot_id, visitor_id, status) "
            "VALUES (:id, :org, :bot, 'v1', 'active')"
        ),
        {"id": conv_id, "org": org_id, "bot": bot_id},
    )
    await session.execute(
        text(
            "INSERT INTO subscriptions "
            "(id, organization_id, provider, provider_customer_id, merchant_account_id, "
            "plan_tier, status, environment, current_period_start, current_period_end) "
            "VALUES (:id, :org, 'razorpay', :pcid, 'default', 'starter', 'active', 'test', :ps, :pe)"
        ),
        {"id": sub_id, "org": org_id, "pcid": f"cust_{sub_id.hex[:12]}", "ps": now - timedelta(days=1), "pe": now + timedelta(days=30)},
    )
    await session.execute(
        text(
            "INSERT INTO organization_billing_periods "
            "(id, organization_id, subscription_id, plan_tier, monthly_token_quota, period_start, period_end, is_active, is_blocked) "
            "VALUES (:id, :org, :sub, 'starter', 1000000, :ps, :pe, true, false)"
        ),
        {"id": bp_id, "org": org_id, "sub": sub_id, "ps": now - timedelta(days=1), "pe": now + timedelta(days=30)},
    )
    await session.execute(
        text(
            "INSERT INTO messages (id, conversation_id, sender_type, content) "
            "VALUES (:id, :conv, 'visitor', 'Hello PG16 stream')"
        ),
        {"id": msg_id, "conv": conv_id},
    )
    await session.commit()
    bot = (await session.execute(select(Chatbot).where(Chatbot.id == bot_id))).scalar_one()
    msg = (await session.execute(select(Message).where(Message.id == msg_id))).scalar_one()
    return {"org_id": org_id, "bot": bot, "conv_id": conv_id, "msg": msg, "bp_id": bp_id}


def _patch_mock_settings(s: MagicMock) -> None:
    s.environment = "test"
    s.llm_provider = "mock"
    s.llm_model = "mock-gpt-4o-mini"
    s.llm_max_context_messages = 10
    s.llm_temperature = 0.7
    s.llm_max_output_tokens = 1000
    s.llm_timeout_seconds = 10.0
    s.managed_gemini_runtime_enabled = False
    s.credit_ledger_enabled = False


@pytest.mark.asyncio
async def test_pg16_concurrent_duplicate_streaming_single_completion() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as seed:
            fx = await _seed_streaming_fixture(seed)

        provider = _SimpleStreamProvider("PG16 winner", delay=0.05)

        async def _run_one() -> list[dict]:
            async with factory() as s:
                return [
                    item
                    async for item in stream_assistant_reply(
                        s,
                        chatbot=fx["bot"],
                        conversation_id=fx["conv_id"],
                        visitor_message=fx["msg"],
                        provider=provider,
                    )
                ]

        with patch("app.services.llm.streaming_orchestrator.settings") as st:
            _patch_mock_settings(st)
            res_a, res_b = await asyncio.gather(_run_one(), _run_one())

        completed_count = sum(1 for r in (res_a, res_b) if r and r[-1]["event"] == "completed")
        assert completed_count == 1
        assert provider.calls == 1

        async with factory() as verify:
            reply_cnt = (
                await verify.execute(
                    text("SELECT count(*) FROM messages WHERE conversation_id = :c AND sender_type = 'assistant'"),
                    {"c": fx["conv_id"]},
                )
            ).scalar_one()
            assert reply_cnt == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pg16_stream_cancel_quarantines_and_blocks_retry() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as seed:
            fx = await _seed_streaming_fixture(seed)

        provider = _SimpleStreamProvider("Partial before cancel", exc=asyncio.CancelledError())
        with patch("app.services.llm.streaming_orchestrator.settings") as st:
            _patch_mock_settings(st)
            async with factory() as s:
                with pytest.raises(asyncio.CancelledError):
                    _ = [
                        item
                        async for item in stream_assistant_reply(
                            s,
                            chatbot=fx["bot"],
                            conversation_id=fx["conv_id"],
                            visitor_message=fx["msg"],
                            provider=provider,
                        )
                    ]

        async with factory() as verify:
            status_val = (
                await verify.execute(
                    text("SELECT status FROM generation_tasks WHERE visitor_message_id = :m"),
                    {"m": fx["msg"].id},
                )
            ).scalar_one()
            assert status_val == GenerationTaskStatus.reconciliation_needed.value
    finally:
        await engine.dispose()
