"""PostgreSQL 16 integration & migration tests for Stage 3B.3-D-E.1 Anthropic cache accounting.

Executed in GitHub Actions against a disposable PostgreSQL 16 database.
Skipped locally unless POSTGRES_TEST_URL / REQUIRE_POSTGRES_TESTS=1 is configured.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import uuid

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.models.billing import LLMUsageLog, OrganizationBillingPeriod
from app.models.chatbot import Chatbot, ChatbotStatus
from app.models.conversation import Conversation, ConversationStatus, Message, MessageSenderType
from app.models.generation import GenerationTask, GenerationTaskStatus
from app.models.generation_attempt import GenerationAttemptStatus, GenerationTaskAttempt
from app.models.organization import Organization
from tests.postgres_api_test_helper import (
    SKIP_IF_OPTIONAL_POSTGRES,
    cleanup_test_organizations,
    create_verified_async_session_factory,
    resolve_verified_async_pg_engine,
)
from tests.postgres_test_guard import resolve_verified_pg_engine

pytestmark = [SKIP_IF_OPTIONAL_POSTGRES, pytest.mark.pg_stage3b3de1_integration]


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
    task_id = uuid.uuid4()
    created_orgs.append(org_id)

    async with session_factory() as db:
        db.add(Organization(id=org_id, name=f"Stage3B3DE1 PG Org {org_id.hex[:8]}"))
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
                name="Stage3B3DE1 PG Bot",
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
        db.add(
            Message(
                id=msg_id,
                conversation_id=conv_id,
                sender_type=MessageSenderType.visitor,
                content="Hello PG16 Anthropic cache accounting",
            )
        )
        db.add(
            GenerationTask(
                id=task_id,
                organization_id=org_id,
                conversation_id=conv_id,
                visitor_message_id=msg_id,
                billing_period_id=bp_id,
                lease_token=uuid.uuid4(),
                lease_expires_at=now + timedelta(minutes=5),
                status=GenerationTaskStatus.completed,
            )
        )
        await db.commit()
    return org_id, bp_id, task_id


def test_pg16_cache_creation_migration_downgrade_backfill_and_reupgrade() -> None:
    """Verify downgrade to c6d7e8f9a0b5, historical row backfill (0 / NULL), and re-upgrade to e8f9a0b1c2d7."""
    engine, _, _ = resolve_verified_pg_engine()
    cfg = AlembicConfig("alembic.ini")
    org_id = uuid.uuid4()
    bp_id = uuid.uuid4()
    log_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    try:
        with engine.connect() as conn:
            versions = [
                r[0]
                for r in conn.execute(text("SELECT version_num FROM alembic_version")).fetchall()
            ]
            assert versions == ["e8f9a0b1c2d7"]

        # Downgrade to c6d7e8f9a0b5
        alembic_command.downgrade(cfg, "c6d7e8f9a0b5")
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO organizations (id, name) VALUES (:id, :name)"),
                {"id": org_id, "name": f"Stage3B3DE1 Hist {org_id.hex[:8]}"},
            )
            conn.execute(
                text(
                    "INSERT INTO organization_billing_periods "
                    "(id, organization_id, plan_tier, period_start, period_end, monthly_token_quota, "
                    "tokens_used, tokens_reserved, cost_micros_used, cost_micros_reserved, is_active, is_blocked) "
                    "VALUES (:id, :org_id, 'free', :start, :end, 100000, 0, 0, 0, 0, true, false)"
                ),
                {
                    "id": bp_id,
                    "org_id": org_id,
                    "start": now - timedelta(days=1),
                    "end": now + timedelta(days=29),
                },
            )
            conn.execute(
                text(
                    "INSERT INTO llm_usage_logs "
                    "(id, organization_id, billing_period_id, provider, model, pricing_version, "
                    "prompt_tokens, cached_prompt_tokens, completion_tokens, total_tokens, cost_micros, latency_ms) "
                    "VALUES (:id, :org_id, :bp_id, 'groq', 'openai/gpt-oss-120b', 'groq-2026-11', 100, 20, 10, 110, 5, 10)"
                ),
                {"id": log_id, "org_id": org_id, "bp_id": bp_id},
            )
            conn.execute(
                text(
                    "INSERT INTO generation_task_attempts "
                    "(id, attempt_number, lease_token, status, provider, model, prompt_tokens, cached_prompt_tokens, completion_tokens) "
                    "VALUES (:id, 1, :lease, 'completed', 'groq', 'openai/gpt-oss-120b', 100, 20, 10)"
                ),
                {"id": attempt_id, "lease": uuid.uuid4()},
            )

        # Re-upgrade to head (e8f9a0b1c2d7)
        alembic_command.upgrade(cfg, "head")
        with engine.connect() as conn:
            versions = [
                r[0]
                for r in conn.execute(text("SELECT version_num FROM alembic_version")).fetchall()
            ]
            assert versions == ["e8f9a0b1c2d7"]
            log_row = conn.execute(
                text(
                    "SELECT cached_prompt_tokens, cache_creation_5m_prompt_tokens, cache_creation_1h_prompt_tokens "
                    "FROM llm_usage_logs WHERE id = :id"
                ),
                {"id": log_id},
            ).one()
            assert log_row == (20, 0, 0)

            att_row = conn.execute(
                text(
                    "SELECT cached_prompt_tokens, cache_creation_5m_prompt_tokens, cache_creation_1h_prompt_tokens "
                    "FROM generation_task_attempts WHERE id = :id"
                ),
                {"id": attempt_id},
            ).one()
            assert att_row == (20, None, None)
    finally:
        alembic_command.upgrade(cfg, "head")
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM generation_task_attempts WHERE id = :id"), {"id": attempt_id})
            conn.execute(text("DELETE FROM llm_usage_logs WHERE id = :id"), {"id": log_id})
            conn.execute(text("DELETE FROM organization_billing_periods WHERE id = :id"), {"id": bp_id})
            conn.execute(text("DELETE FROM organizations WHERE id = :id"), {"id": org_id})
        engine.dispose()


@pytest.mark.asyncio
async def test_pg16_usage_log_check_constraint_enforces_ttl_bounds(pg16_session_factory) -> None:
    """Verify ck_usage_logs_non_negative rejects negative TTL values and combined sum > prompt_tokens."""
    session_factory, created_orgs = pg16_session_factory
    org_id, bp_id, task_id = await _seed_org_period_task(session_factory, created_orgs)

    # Valid boundary row: sum == prompt_tokens
    async with session_factory() as db:
        db.add(
            LLMUsageLog(
                id=uuid.uuid4(),
                organization_id=org_id,
                billing_period_id=bp_id,
                generation_task_id=task_id,
                provider="test",
                model="test-model",
                pricing_version="test-v1",
                prompt_tokens=100,
                cached_prompt_tokens=40,
                cache_creation_5m_prompt_tokens=30,
                cache_creation_1h_prompt_tokens=30,
                completion_tokens=10,
                total_tokens=110,
                cost_micros=5,
                latency_ms=10,
            )
        )
        await db.commit()

    # Negative 5m rejected
    with pytest.raises(IntegrityError):
        async with session_factory() as db:
            db.add(
                LLMUsageLog(
                    id=uuid.uuid4(),
                    organization_id=org_id,
                    billing_period_id=bp_id,
                    provider="test",
                    model="test-model",
                    pricing_version="test-v1",
                    prompt_tokens=100,
                    cached_prompt_tokens=0,
                    cache_creation_5m_prompt_tokens=-1,
                    cache_creation_1h_prompt_tokens=0,
                    completion_tokens=10,
                    total_tokens=110,
                    cost_micros=5,
                    latency_ms=10,
                )
            )
            await db.commit()

    # Combined sum > prompt_tokens rejected
    with pytest.raises(IntegrityError):
        async with session_factory() as db:
            db.add(
                LLMUsageLog(
                    id=uuid.uuid4(),
                    organization_id=org_id,
                    billing_period_id=bp_id,
                    provider="test",
                    model="test-model",
                    pricing_version="test-v1",
                    prompt_tokens=100,
                    cached_prompt_tokens=40,
                    cache_creation_5m_prompt_tokens=30,
                    cache_creation_1h_prompt_tokens=31,
                    completion_tokens=10,
                    total_tokens=110,
                    cost_micros=5,
                    latency_ms=10,
                )
            )
            await db.commit()


@pytest.mark.asyncio
async def test_pg16_attempt_check_constraint_enforces_ttl_and_null_rules(pg16_session_factory) -> None:
    """Verify ck_attempt_tokens_cost rejects non-null TTL with NULL prompt_tokens and sum > prompt_tokens."""
    session_factory, created_orgs = pg16_session_factory
    _, _, task_id = await _seed_org_period_task(session_factory, created_orgs)

    # Valid row: exact boundary sum == prompt_tokens
    async with session_factory() as db:
        db.add(
            GenerationTaskAttempt(
                id=uuid.uuid4(),
                generation_task_id=task_id,
                attempt_number=1,
                lease_token=uuid.uuid4(),
                status=GenerationAttemptStatus.completed,
                provider="test",
                model="test-model",
                prompt_tokens=100,
                cached_prompt_tokens=20,
                cache_creation_5m_prompt_tokens=50,
                cache_creation_1h_prompt_tokens=30,
                completion_tokens=10,
            )
        )
        await db.commit()

    # Non-null 5m with NULL prompt_tokens rejected
    with pytest.raises(IntegrityError):
        async with session_factory() as db:
            db.add(
                GenerationTaskAttempt(
                    id=uuid.uuid4(),
                    generation_task_id=task_id,
                    attempt_number=2,
                    lease_token=uuid.uuid4(),
                    status=GenerationAttemptStatus.completed,
                    provider="test",
                    model="test-model",
                    prompt_tokens=None,
                    cache_creation_5m_prompt_tokens=0,
                )
            )
            await db.commit()

    # Combined sum > prompt_tokens rejected
    with pytest.raises(IntegrityError):
        async with session_factory() as db:
            db.add(
                GenerationTaskAttempt(
                    id=uuid.uuid4(),
                    generation_task_id=task_id,
                    attempt_number=3,
                    lease_token=uuid.uuid4(),
                    status=GenerationAttemptStatus.completed,
                    provider="test",
                    model="test-model",
                    prompt_tokens=100,
                    cached_prompt_tokens=40,
                    cache_creation_5m_prompt_tokens=40,
                    cache_creation_1h_prompt_tokens=21,
                )
            )
            await db.commit()
