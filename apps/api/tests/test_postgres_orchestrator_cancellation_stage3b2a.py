"""PostgreSQL 16 integration tests for Stage 3B.2a cancellation quarantine & attribution.

Executed in GitHub Actions against a disposable PostgreSQL 16 database.
Skipped locally unless POSTGRES_TEST_URL / REQUIRE_POSTGRES_TESTS=1 is configured.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.billing import (
    LLMUsageLog,
    OrganizationBillingPeriod,
    ReservationStatus,
    UsageReservation,
)
from app.models.chatbot import Chatbot, ChatbotStatus
from app.models.conversation import Conversation, ConversationStatus, Message, MessageSenderType
from app.models.generation import GenerationTask, GenerationTaskStatus
from app.models.generation_attempt import GenerationAttemptStatus, GenerationTaskAttempt
from app.models.organization import Organization
from app.services.billing.pricing import GROQ_GPT_OSS_120B_PRICING
from app.services.llm.base import BaseLLMProvider, LLMResponse, LLMUsage
from app.services.llm.orchestrator import orchestrate_assistant_reply
from tests.postgres_api_test_helper import (
    SKIP_IF_OPTIONAL_POSTGRES,
    cleanup_test_organizations,
    create_verified_async_session_factory,
    resolve_verified_async_pg_engine,
)

pytestmark = [SKIP_IF_OPTIONAL_POSTGRES, pytest.mark.pg_stage3b2a_integration]


@pytest_asyncio.fixture
async def pg16_session_factory():
    engine, _, _ = await resolve_verified_async_pg_engine()
    session_factory = create_verified_async_session_factory(engine)
    created_orgs: list[uuid.UUID] = []
    try:
        yield session_factory, created_orgs
    finally:
        await cleanup_test_organizations(session_factory, created_orgs)
        await engine.dispose()


async def _seed_org_and_message(session_factory, created_orgs: list[uuid.UUID]):
    now = datetime.now(timezone.utc)
    org_id = uuid.uuid4()
    bp_id = uuid.uuid4()
    bot_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    msg_id = uuid.uuid4()
    created_orgs.append(org_id)

    async with session_factory() as db:
        org = Organization(id=org_id, name=f"Stage3B2a PG Org {org_id.hex[:8]}")
        bp = OrganizationBillingPeriod(
            id=bp_id,
            organization_id=org_id,
            plan_tier="free",
            period_start=now - timedelta(days=1),
            period_end=now + timedelta(days=29),
            monthly_token_quota=100_000,
            tokens_used=0,
            tokens_reserved=0,
            cost_micros_used=0,
            cost_micros_reserved=0,
            is_active=True,
            is_blocked=False,
        )
        bot = Chatbot(
            id=bot_id,
            organization_id=org_id,
            name="PG16 Cancel Test Bot",
            instructions="Be concise.",
            status=ChatbotStatus.active,
        )
        conv = Conversation(
            id=conv_id,
            organization_id=org_id,
            chatbot_id=bot_id,
            visitor_id="pg16-visitor",
            status=ConversationStatus.active,
        )
        msg = Message(
            id=msg_id,
            conversation_id=conv_id,
            sender_type=MessageSenderType.visitor,
            content="Hello PostgreSQL 16 cancellation test",
        )
        db.add_all([org, bp, bot, conv, msg])
        await db.commit()
    return org_id, bp_id, bot_id, conv_id, msg_id


@pytest.mark.asyncio
async def test_pg16_cancellation_during_phase6_persists_quarantine_and_preserves_reservation(
    pg16_session_factory,
) -> None:
    """Real PG16: asyncio.CancelledError during provider I/O commits ambiguous attempt,
    reconciliation_needed task, preserves active reservation, and re-raises CancelledError."""
    session_factory, created_orgs = pg16_session_factory
    org_id, bp_id, bot_id, conv_id, msg_id = await _seed_org_and_message(
        session_factory, created_orgs
    )

    started = asyncio.Event()

    class HangingGroqProvider(BaseLLMProvider):
        provider_name = "groq"

        async def generate_reply(self, *args, **kwargs) -> LLMResponse:
            started.set()
            await asyncio.sleep(30)
            raise AssertionError("Expected cancellation")

    async with session_factory() as db:
        bot = (await db.execute(select(Chatbot).where(Chatbot.id == bot_id))).scalar_one()
        visitor_msg = (await db.execute(select(Message).where(Message.id == msg_id))).scalar_one()

        with patch("app.services.llm.orchestrator.settings") as orch_settings:
            orch_settings.llm_provider = "groq"
            orch_settings.llm_model = "openai/gpt-oss-120b"
            orch_settings.llm_max_context_messages = 10
            orch_settings.llm_temperature = 0.7
            orch_settings.llm_max_output_tokens = 1000
            orch_settings.llm_timeout_seconds = 10.0

            coro_task = asyncio.create_task(
                orchestrate_assistant_reply(
                    db,
                    chatbot=bot,
                    conversation_id=conv_id,
                    visitor_message=visitor_msg,
                    pricing=GROQ_GPT_OSS_120B_PRICING,
                    provider=HangingGroqProvider(),
                )
            )
            await started.wait()
            coro_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await coro_task

    # Verify in a completely separate fresh PostgreSQL 16 session
    async with session_factory() as verify_db:
        task_row = (
            await verify_db.execute(
                select(GenerationTask).where(GenerationTask.visitor_message_id == msg_id)
            )
        ).scalar_one()
        attempt_row = (
            await verify_db.execute(
                select(GenerationTaskAttempt).where(
                    GenerationTaskAttempt.generation_task_id == task_row.id
                )
            )
        ).scalar_one()
        res_row = (
            await verify_db.execute(
                select(UsageReservation).where(
                    UsageReservation.generation_task_id == task_row.id
                )
            )
        ).scalar_one()
        bp_row = (
            await verify_db.execute(
                select(OrganizationBillingPeriod).where(OrganizationBillingPeriod.id == bp_id)
            )
        ).scalar_one()
        logs = (
            await verify_db.execute(
                select(LLMUsageLog).where(LLMUsageLog.generation_task_id == task_row.id)
            )
        ).scalars().all()

        assert task_row.status == GenerationTaskStatus.reconciliation_needed
        assert attempt_row.status == GenerationAttemptStatus.ambiguous
        assert attempt_row.provider == "groq"
        assert attempt_row.error_type == "CancelledError"
        assert res_row.status == ReservationStatus.active
        assert bp_row.tokens_reserved == res_row.tokens_reserved
        assert bp_row.tokens_reserved > 0
        assert len(logs) == 0


@pytest.mark.asyncio
async def test_pg16_cancellation_during_transaction2_persists_quarantine_and_preserves_reservation(
    pg16_session_factory,
) -> None:
    """Real PG16: asyncio.CancelledError during Transaction 2 rolls back partial settlement,
    commits ambiguous attempt and reconciliation_needed task, and preserves active reservation."""
    session_factory, created_orgs = pg16_session_factory
    org_id, bp_id, bot_id, conv_id, msg_id = await _seed_org_and_message(
        session_factory, created_orgs
    )

    class FastGroqProvider(BaseLLMProvider):
        provider_name = "groq"

        async def generate_reply(self, *args, **kwargs) -> LLMResponse:
            return LLMResponse(
                content="Fast PG16 reply",
                model="openai/gpt-oss-120b",
                usage=LLMUsage(prompt_tokens=20, completion_tokens=10, total_tokens=30),
                latency_ms=42,
                request_id="req_pg16_tx2_cancel",
            )

    async def cancel_during_settle(*args, **kwargs):
        raise asyncio.CancelledError()

    async with session_factory() as db:
        bot = (await db.execute(select(Chatbot).where(Chatbot.id == bot_id))).scalar_one()
        visitor_msg = (await db.execute(select(Message).where(Message.id == msg_id))).scalar_one()

        with patch("app.services.llm.orchestrator.settings") as orch_settings, patch(
            "app.services.llm.orchestrator.settle_reservation",
            new=cancel_during_settle,
        ):
            orch_settings.llm_provider = "groq"
            orch_settings.llm_model = "openai/gpt-oss-120b"
            orch_settings.llm_max_context_messages = 10
            orch_settings.llm_temperature = 0.7
            orch_settings.llm_max_output_tokens = 1000
            orch_settings.llm_timeout_seconds = 10.0

            with pytest.raises(asyncio.CancelledError):
                await orchestrate_assistant_reply(
                    db,
                    chatbot=bot,
                    conversation_id=conv_id,
                    visitor_message=visitor_msg,
                    pricing=GROQ_GPT_OSS_120B_PRICING,
                    provider=FastGroqProvider(),
                )

    async with session_factory() as verify_db:
        task_row = (
            await verify_db.execute(
                select(GenerationTask).where(GenerationTask.visitor_message_id == msg_id)
            )
        ).scalar_one()
        attempt_row = (
            await verify_db.execute(
                select(GenerationTaskAttempt).where(
                    GenerationTaskAttempt.generation_task_id == task_row.id
                )
            )
        ).scalar_one()
        res_row = (
            await verify_db.execute(
                select(UsageReservation).where(
                    UsageReservation.generation_task_id == task_row.id
                )
            )
        ).scalar_one()

        assert task_row.status == GenerationTaskStatus.reconciliation_needed
        assert attempt_row.status == GenerationAttemptStatus.ambiguous
        assert attempt_row.provider == "groq"
        assert attempt_row.error_type == "CancelledError"
        assert res_row.status == ReservationStatus.active
