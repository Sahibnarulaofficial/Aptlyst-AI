"""PostgreSQL 16 integration & migration tests for Stage 3B.2b cached-token accounting.

Executed in GitHub Actions against a disposable PostgreSQL 16 database.
Skipped locally unless POSTGRES_TEST_URL / REQUIRE_POSTGRES_TESTS=1 is configured.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import uuid
from unittest.mock import AsyncMock, patch

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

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
from app.schemas.conversation import GenerationStatus
from app.services.billing.pricing import GROQ_GPT_OSS_120B_PRICING
from app.services.llm.base import BaseLLMProvider, LLMResponse, LLMUsage
from app.services.llm.orchestrator import orchestrate_assistant_reply
from tests.postgres_api_test_helper import (
    SKIP_IF_OPTIONAL_POSTGRES,
    cleanup_test_organizations,
    create_verified_async_session_factory,
    resolve_verified_async_pg_engine,
)
from tests.postgres_test_guard import resolve_verified_pg_engine

pytestmark = [SKIP_IF_OPTIONAL_POSTGRES, pytest.mark.pg_stage3b2b_integration]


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


async def _seed_org_period_task(session_factory, created_orgs: list[uuid.UUID]):
    now = datetime.now(timezone.utc)
    org_id = uuid.uuid4()
    bp_id = uuid.uuid4()
    bot_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    msg_id = uuid.uuid4()
    created_orgs.append(org_id)

    async with session_factory() as db:
        db.add(Organization(id=org_id, name=f"Stage3B2b PG Org {org_id.hex[:8]}"))
        db.add(
            OrganizationBillingPeriod(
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
        )
        db.add(
            Chatbot(
                id=bot_id,
                organization_id=org_id,
                name="Stage3B2b PG Bot",
                status=ChatbotStatus.active,
                instructions="You are helpful.",
            )
        )
        db.add(
            Conversation(
                id=conv_id,
                organization_id=org_id,
                chatbot_id=bot_id,
                visitor_id=f"vis_{org_id.hex[:12]}",
                status=ConversationStatus.active,
            )
        )
        visitor_msg = Message(
            id=msg_id,
            conversation_id=conv_id,
            sender_type=MessageSenderType.visitor,
            content="Hello PG16 cached tokens",
        )
        db.add(visitor_msg)
        await db.commit()
        return org_id, bp_id, bot_id, conv_id, msg_id


def test_pg16_cached_tokens_migration_downgrade_backfill_and_upgrade() -> None:
    """Verify downgrade to a4b5c6d7e8f3, historical row backfill (0 and NULL), and re-upgrade to b5c6d7e8f9a4."""
    engine, _, _ = resolve_verified_pg_engine()
    cfg = AlembicConfig("alembic.ini")
    org_id = uuid.uuid4()
    bp_id = uuid.uuid4()
    bot_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    msg_id = uuid.uuid4()
    task_id = uuid.uuid4()
    usage_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    now = datetime.now(timezone.utc)

    try:
        with engine.connect() as conn:
            versions = [r[0] for r in conn.execute(text("SELECT version_num FROM alembic_version")).fetchall()]
            assert versions == ["b5c6d7e8f9a4"]

        # Downgrade to previous revision a4b5c6d7e8f3
        alembic_command.downgrade(cfg, "a4b5c6d7e8f3")
        with engine.connect() as conn:
            cols_usage = {
                r[0]
                for r in conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'llm_usage_logs'"
                    )
                ).fetchall()
            }
            cols_attempt = {
                r[0]
                for r in conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'generation_task_attempts'"
                    )
                ).fetchall()
            }
            assert "cached_prompt_tokens" not in cols_usage
            assert "cached_prompt_tokens" not in cols_attempt

        # Seed historical pre-3B.2b rows at a4b5c6d7e8f3
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO organizations (id, name, created_at, updated_at) VALUES (:id, :name, :now, :now)"),
                {"id": str(org_id), "name": f"MigTest {org_id.hex[:8]}", "now": now},
            )
            conn.execute(
                text(
                    "INSERT INTO organization_billing_periods "
                    "(id, organization_id, plan_tier, period_start, period_end, monthly_token_quota, "
                    "tokens_used, tokens_reserved, cost_micros_used, cost_micros_reserved, is_active, is_blocked, created_at, updated_at) "
                    "VALUES (:id, :org_id, 'free', :start, :end, 100000, 0, 0, 0, 0, true, false, :now, :now)"
                ),
                {"id": str(bp_id), "org_id": str(org_id), "start": now - timedelta(days=1), "end": now + timedelta(days=29), "now": now},
            )
            conn.execute(
                text(
                    "INSERT INTO llm_usage_logs "
                    "(id, organization_id, billing_period_id, provider, model, pricing_version, "
                    "prompt_tokens, completion_tokens, total_tokens, cost_micros, latency_ms, created_at) "
                    "VALUES (:id, :org_id, :bp_id, 'groq', 'openai/gpt-oss-120b', 'groq-2026-11', 100, 20, 120, 27, 10, :now)"
                ),
                {"id": str(usage_id), "org_id": str(org_id), "bp_id": str(bp_id), "now": now},
            )
            conn.execute(
                text(
                    "INSERT INTO chatbots (id, organization_id, name, instructions, status, created_at, updated_at) "
                    "VALUES (:id, :org_id, 'MigBot', 'Help', 'active', :now, :now)"
                ),
                {"id": str(bot_id), "org_id": str(org_id), "now": now},
            )
            conn.execute(
                text(
                    "INSERT INTO conversations (id, organization_id, chatbot_id, visitor_id, status, created_at, updated_at) "
                    "VALUES (:id, :org_id, :bot_id, 'mig-vis', 'active', :now, :now)"
                ),
                {"id": str(conv_id), "org_id": str(org_id), "bot_id": str(bot_id), "now": now},
            )
            conn.execute(
                text(
                    "INSERT INTO messages (id, conversation_id, sender_type, content, created_at) "
                    "VALUES (:id, :conv_id, 'visitor', 'hi', :now)"
                ),
                {"id": str(msg_id), "conv_id": str(conv_id), "now": now},
            )
            conn.execute(
                text(
                    "INSERT INTO generation_tasks "
                    "(id, organization_id, billing_period_id, conversation_id, visitor_message_id, status, lease_token, lease_expires_at, attempts, max_attempts, lease_version, created_at, updated_at) "
                    "VALUES (:id, :org_id, :bp_id, :conv_id, :msg_id, 'failed', :lease_tok, :lease_exp, 1, 3, 1, :now, :now)"
                ),
                {
                    "id": str(task_id),
                    "org_id": str(org_id),
                    "bp_id": str(bp_id),
                    "conv_id": str(conv_id),
                    "msg_id": str(msg_id),
                    "lease_tok": str(uuid.uuid4()),
                    "lease_exp": now + timedelta(minutes=5),
                    "now": now,
                },
            )
            conn.execute(
                text(
                    "INSERT INTO generation_task_attempts "
                    "(id, generation_task_id, attempt_number, lease_token, status, provider, model, created_at, updated_at) "
                    "VALUES (:id, :task_id, 1, :lease_tok, 'failed', 'groq', 'openai/gpt-oss-120b', :now, :now)"
                ),
                {"id": str(attempt_id), "task_id": str(task_id), "lease_tok": str(uuid.uuid4()), "now": now},
            )

        # Re-upgrade to head (b5c6d7e8f9a4)
        alembic_command.upgrade(cfg, "head")
        with engine.connect() as conn:
            versions = [r[0] for r in conn.execute(text("SELECT version_num FROM alembic_version")).fetchall()]
            assert versions == ["b5c6d7e8f9a4"]
            usage_cached = conn.execute(
                text("SELECT cached_prompt_tokens FROM llm_usage_logs WHERE id = :id"),
                {"id": str(usage_id)},
            ).scalar_one()
            attempt_cached = conn.execute(
                text("SELECT cached_prompt_tokens FROM generation_task_attempts WHERE id = :id"),
                {"id": str(attempt_id)},
            ).scalar_one()
            assert usage_cached == 0
            assert attempt_cached is None
    finally:
        # Ensure head is restored and seeded test rows are cleaned up
        alembic_command.upgrade(cfg, "head")
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM generation_task_attempts WHERE id = :id"), {"id": str(attempt_id)})
            conn.execute(text("DELETE FROM generation_tasks WHERE id = :id"), {"id": str(task_id)})
            conn.execute(text("DELETE FROM messages WHERE id = :id"), {"id": str(msg_id)})
            conn.execute(text("DELETE FROM conversations WHERE id = :id"), {"id": str(conv_id)})
            conn.execute(text("DELETE FROM chatbots WHERE id = :id"), {"id": str(bot_id)})
            conn.execute(text("DELETE FROM llm_usage_logs WHERE id = :id"), {"id": str(usage_id)})
            conn.execute(text("DELETE FROM organization_billing_periods WHERE id = :id"), {"id": str(bp_id)})
            conn.execute(text("DELETE FROM organizations WHERE id = :id"), {"id": str(org_id)})
        engine.dispose()


@pytest.mark.asyncio
async def test_pg16_cached_tokens_check_constraints(pg16_session_factory) -> None:
    """Verify PG16 CHECK constraints on llm_usage_logs and generation_task_attempts."""
    session_factory, created_orgs = pg16_session_factory
    org_id, bp_id, _, conv_id, msg_id = await _seed_org_period_task(session_factory, created_orgs)

    # 1. llm_usage_logs rejects cached_prompt_tokens < 0 and cached_prompt_tokens > prompt_tokens
    for bad_cached in (-1, 101):
        async with session_factory() as db:
            db.add(
                LLMUsageLog(
                    id=uuid.uuid4(),
                    organization_id=org_id,
                    billing_period_id=bp_id,
                    provider="groq",
                    model="openai/gpt-oss-120b",
                    pricing_version="groq-2026-11",
                    prompt_tokens=100,
                    cached_prompt_tokens=bad_cached,
                    completion_tokens=10,
                    total_tokens=110,
                    cost_micros=20,
                    latency_ms=10,
                )
            )
            with pytest.raises(IntegrityError):
                await db.commit()
            await db.rollback()

    # 2. generation_task_attempts rejects:
    #    (prompt_tokens=None, cached=0), (prompt_tokens=100, cached=-1), (prompt_tokens=100, cached=101)
    async with session_factory() as db:
        task = GenerationTask(
            id=uuid.uuid4(),
            organization_id=org_id,
            billing_period_id=bp_id,
            conversation_id=conv_id,
            visitor_message_id=msg_id,
            status=GenerationTaskStatus.pending,
            lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        db.add(task)
        await db.commit()
        task_id = task.id

    invalid_cases = [
        (None, 0),
        (100, -1),
        (100, 101),
    ]
    for idx, (p_tok, c_tok) in enumerate(invalid_cases, start=1):
        async with session_factory() as db:
            db.add(
                GenerationTaskAttempt(
                    id=uuid.uuid4(),
                    generation_task_id=task_id,
                    attempt_number=idx,
                    lease_token=uuid.uuid4(),
                    status=GenerationAttemptStatus.claimed,
                    provider="groq",
                    model="openai/gpt-oss-120b",
                    prompt_tokens=p_tok,
                    cached_prompt_tokens=c_tok,
                )
            )
            with pytest.raises(IntegrityError):
                await db.commit()
            await db.rollback()

    # Valid cases: (None, None), (100, 0), (100, 100)
    for idx, (p_tok, c_tok) in enumerate([(None, None), (100, 0), (100, 100)], start=10):
        async with session_factory() as db:
            db.add(
                GenerationTaskAttempt(
                    id=uuid.uuid4(),
                    generation_task_id=task_id,
                    attempt_number=idx,
                    lease_token=uuid.uuid4(),
                    status=GenerationAttemptStatus.completed if p_tok is not None else GenerationAttemptStatus.ambiguous,
                    provider="groq",
                    model="openai/gpt-oss-120b",
                    prompt_tokens=p_tok,
                    cached_prompt_tokens=c_tok,
                )
            )
            await db.commit()


@pytest.mark.asyncio
async def test_pg16_orchestrate_cached_tokens_settlement_and_quarantine(pg16_session_factory) -> None:
    """Real PG16 orchestration settles cached tokens at split rate and preserves them on Tx2 quarantine."""
    session_factory, created_orgs = pg16_session_factory
    org_id, _, bot_id, conv_id, msg_id = await _seed_org_period_task(session_factory, created_orgs)

    class CachedGroqProvider(BaseLLMProvider):
        provider_name = "groq"

        async def generate_reply(self, *args, **kwargs) -> LLMResponse:
            return LLMResponse(
                content="PG16 cached reply",
                model="openai/gpt-oss-120b",
                usage=LLMUsage(
                    prompt_tokens=1000,
                    completion_tokens=100,
                    total_tokens=1100,
                    cached_prompt_tokens=600,
                ),
                latency_ms=25,
                request_id="req_pg16_cached",
            )

    with patch("app.services.llm.orchestrator.settings") as orch_settings:
        orch_settings.llm_provider = "groq"
        orch_settings.llm_model = "openai/gpt-oss-120b"
        orch_settings.llm_max_context_messages = 10
        orch_settings.llm_temperature = 0.7
        orch_settings.llm_max_output_tokens = 1000
        orch_settings.llm_timeout_seconds = 10.0

        async with session_factory() as db:
            bot = await db.get(Chatbot, bot_id)
            visitor_msg = await db.get(Message, msg_id)
            assert bot is not None and visitor_msg is not None
            res = await orchestrate_assistant_reply(
                db,
                chatbot=bot,
                conversation_id=conv_id,
                visitor_message=visitor_msg,
                pricing=GROQ_GPT_OSS_120B_PRICING,
                provider=CachedGroqProvider(),
            )
            assert res.status == GenerationStatus.completed
            assert res.cost_micros == 165
            assert res.usage_log is not None
            assert res.usage_log.cached_prompt_tokens == 600
            assert res.attempt is not None
            assert res.attempt.cached_prompt_tokens == 600

    # Verify quarantine preservation on Tx2 failure in PG16
    _, _, bot_id2, conv_id2, msg_id2 = await _seed_org_period_task(session_factory, created_orgs)
    with patch("app.services.llm.orchestrator.settings") as orch_settings, \
         patch("app.services.llm.orchestrator.settle_reservation", new=AsyncMock(side_effect=RuntimeError("pg16 tx2 fail"))):
        orch_settings.llm_provider = "groq"
        orch_settings.llm_model = "openai/gpt-oss-120b"
        orch_settings.llm_max_context_messages = 10
        orch_settings.llm_temperature = 0.7
        orch_settings.llm_max_output_tokens = 1000
        orch_settings.llm_timeout_seconds = 10.0

        async with session_factory() as db:
            bot2 = await db.get(Chatbot, bot_id2)
            visitor_msg2 = await db.get(Message, msg_id2)
            assert bot2 is not None and visitor_msg2 is not None
            res2 = await orchestrate_assistant_reply(
                db,
                chatbot=bot2,
                conversation_id=conv_id2,
                visitor_message=visitor_msg2,
                pricing=GROQ_GPT_OSS_120B_PRICING,
                provider=CachedGroqProvider(),
            )
            assert res2.status == GenerationStatus.failed
            assert res2.attempt is not None
            assert res2.attempt.cached_prompt_tokens == 600
