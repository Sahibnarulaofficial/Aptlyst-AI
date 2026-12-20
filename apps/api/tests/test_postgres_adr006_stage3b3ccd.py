"""PostgreSQL 16 integration tests for Stage 3B.3-C-C-D ADR-006 environment isolation.

Executes real SQLAlchemy SQL queries against disposable PostgreSQL 16 in GitHub Actions.
Skipped locally unless POSTGRES_TEST_URL / REQUIRE_POSTGRES_TESTS=1 is configured.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.config import settings
from app.models.billing import OrganizationBillingPeriod
from app.models.chatbot import Chatbot, ChatbotStatus
from app.models.conversation import Conversation, ConversationStatus, Message, MessageSenderType
from app.models.generation import GenerationTask, GenerationTaskStatus
from app.models.organization import Organization
from app.models.subscription import Subscription, SubscriptionStatus
from app.services.billing.accounting import AccountingErrorCode, reserve_usage
from app.services.billing.pricing import MOCK_GPT_4O_MINI_PRICING
from app.services.llm.entitlements import (
    BYOKProviderConfig,
    EntitlementBlockReason,
    InferenceEntitlementMode,
    resolve_organization_llm_entitlement,
)
from tests.postgres_api_test_helper import (
    SKIP_IF_OPTIONAL_POSTGRES,
    cleanup_test_organizations,
    create_verified_async_session_factory,
    resolve_verified_async_pg_engine,
)

pytestmark = [SKIP_IF_OPTIONAL_POSTGRES, pytest.mark.pg_stage3b3ccd_integration]


async def _cleanup_orgs(session_factory, org_ids: list[uuid.UUID]) -> None:
    if not org_ids:
        return
    async with session_factory() as db:
        from app.models.billing import UsageReservation

        await db.execute(delete(UsageReservation).where(UsageReservation.organization_id.in_(org_ids)))
        await db.execute(delete(GenerationTask).where(GenerationTask.organization_id.in_(org_ids)))
        bot_subq = select(Chatbot.id).where(Chatbot.organization_id.in_(org_ids))
        conv_subq = select(Conversation.id).where(Conversation.chatbot_id.in_(bot_subq))
        await db.execute(delete(Message).where(Message.conversation_id.in_(conv_subq)))
        await db.execute(delete(Conversation).where(Conversation.chatbot_id.in_(bot_subq)))
        await db.execute(delete(Chatbot).where(Chatbot.organization_id.in_(org_ids)))
        await db.execute(delete(Subscription).where(Subscription.organization_id.in_(org_ids)))
        await db.commit()
    await cleanup_test_organizations(session_factory, org_ids)


@pytest_asyncio.fixture
async def pg16_session_factory():
    engine, _, _ = await resolve_verified_async_pg_engine()
    session_factory = create_verified_async_session_factory(engine)
    created_orgs: list[uuid.UUID] = []
    try:
        yield session_factory, created_orgs
    finally:
        await _cleanup_orgs(session_factory, created_orgs)
        await engine.dispose()


async def _seed_org_period_and_sub(
    session_factory,
    *,
    org_id: uuid.UUID,
    sub_env: str,
    sub_status: SubscriptionStatus = SubscriptionStatus.active,
    plan_tier: str = "pro",
) -> tuple[uuid.UUID, uuid.UUID, datetime]:
    now = datetime.now(timezone.utc)
    async with session_factory() as db:
        db.add(Organization(id=org_id, name=f"ADR006 Org {org_id.hex[:8]}"))
        await db.flush()
        bp = OrganizationBillingPeriod(
            id=uuid.uuid4(),
            organization_id=org_id,
            plan_tier=plan_tier,
            period_start=now - timedelta(days=1),
            period_end=now + timedelta(days=30),
            monthly_token_quota=500_000,
            tokens_used=0,
            tokens_reserved=0,
            cost_micros_used=0,
            cost_micros_reserved=0,
            is_active=True,
            is_blocked=False,
        )
        db.add(bp)
        db.add(
            Subscription(
                id=uuid.uuid4(),
                organization_id=org_id,
                provider="razorpay",
                provider_customer_id=f"cust_{org_id.hex[:8]}",
                provider_subscription_id=f"sub_{org_id.hex[:8]}",
                merchant_account_id="ci_test_merchant",
                environment=sub_env,
                plan_tier=plan_tier,
                status=sub_status,
                current_period_start=now - timedelta(days=1),
                current_period_end=now + timedelta(days=30),
            )
        )
        bot = Chatbot(
            id=uuid.uuid4(),
            organization_id=org_id,
            name="ADR006 Bot",
            status=ChatbotStatus.active,
            instructions="You are a test assistant.",
        )
        db.add(bot)
        await db.flush()
        conv = Conversation(
            id=uuid.uuid4(),
            organization_id=org_id,
            chatbot_id=bot.id,
            visitor_id=f"sess_{org_id.hex[:8]}",
            status=ConversationStatus.active,
        )
        db.add(conv)
        await db.flush()
        msg = Message(
            id=uuid.uuid4(),
            conversation_id=conv.id,
            sender_type=MessageSenderType.visitor,
            content="Hello",
        )
        db.add(msg)
        await db.flush()
        task = GenerationTask(
            id=uuid.uuid4(),
            organization_id=org_id,
            billing_period_id=bp.id,
            conversation_id=conv.id,
            visitor_message_id=msg.id,
            status=GenerationTaskStatus.pending,
            lease_token=uuid.uuid4(),
            lease_expires_at=now + timedelta(minutes=5),
        )
        db.add(task)
        await db.commit()
        return bp.id, task.id, now


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runtime_env", "sub_env", "expected_success"),
    [
        ("test", "test", True),
        ("test", "live", False),
        ("production", "live", True),
        ("production", "test", False),
    ],
)
async def test_pg16_reserve_usage_enforces_exact_adr006_environment(
    pg16_session_factory,
    monkeypatch: pytest.MonkeyPatch,
    runtime_env: str,
    sub_env: str,
    expected_success: bool,
) -> None:
    """Real PG16 SQL verifies reserve_usage and diagnostic query enforce exact ADR-006 provenance."""
    session_factory, created_orgs = pg16_session_factory
    org_id = uuid.uuid4()
    created_orgs.append(org_id)
    bp_id, task_id, now = await _seed_org_period_and_sub(
        session_factory,
        org_id=org_id,
        sub_env=sub_env,
    )

    monkeypatch.setattr(settings, "environment", runtime_env)
    async with session_factory() as db:
        res = await reserve_usage(
            db,
            organization_id=org_id,
            task_id=task_id,
            billing_period_id=bp_id,
            pricing=MOCK_GPT_4O_MINI_PRICING,
            now=now,
        )
        assert res.success is expected_success
        if not expected_success:
            # Diagnostic fallback query must NOT report SUBSCRIPTION_INACTIVE from cross-env row
            assert res.error_code == AccountingErrorCode.SUBSCRIPTION_NOT_FOUND
        await db.rollback()


@pytest.mark.asyncio
async def test_pg16_diagnostic_query_excludes_cross_environment_canceled_subscription(
    pg16_session_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A canceled subscription from another environment must not leak into diagnostic error codes."""
    session_factory, created_orgs = pg16_session_factory
    org_id = uuid.uuid4()
    created_orgs.append(org_id)
    bp_id, task_id, now = await _seed_org_period_and_sub(
        session_factory,
        org_id=org_id,
        sub_env="live",
        sub_status=SubscriptionStatus.canceled,
    )

    monkeypatch.setattr(settings, "environment", "test")
    async with session_factory() as db:
        res = await reserve_usage(
            db,
            organization_id=org_id,
            task_id=task_id,
            billing_period_id=bp_id,
            pricing=MOCK_GPT_4O_MINI_PRICING,
            now=now,
        )
        assert res.success is False
        assert res.error_code == AccountingErrorCode.SUBSCRIPTION_NOT_FOUND
        await db.rollback()


@pytest.mark.asyncio
async def test_pg16_inference_entitlement_enforces_exact_adr006_and_org_scoping(
    pg16_session_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real PG16 SQL verifies resolve_organization_llm_entitlement matches runtime env and org_id."""
    session_factory, created_orgs = pg16_session_factory
    org_test = uuid.uuid4()
    org_live = uuid.uuid4()
    created_orgs.extend([org_test, org_live])
    await _seed_org_period_and_sub(session_factory, org_id=org_test, sub_env="test")
    await _seed_org_period_and_sub(session_factory, org_id=org_live, sub_env="live")
    byok = BYOKProviderConfig(provider_name="openai", model_name="gpt-4o-mini", has_valid_key=True)

    monkeypatch.setattr(settings, "environment", "test")
    async with session_factory() as db:
        ent_ok = await resolve_organization_llm_entitlement(db, organization_id=org_test, byok_config=byok)
        assert ent_ok.is_allowed is True
        assert ent_ok.mode == InferenceEntitlementMode.PAID_BYOK

        ent_cross_env = await resolve_organization_llm_entitlement(db, organization_id=org_live, byok_config=byok)
        assert ent_cross_env.is_allowed is False
        assert ent_cross_env.block_reason == EntitlementBlockReason.SUBSCRIPTION_NOT_FOUND

    monkeypatch.setattr(settings, "environment", "production")
    async with session_factory() as db:
        ent_prod_ok = await resolve_organization_llm_entitlement(db, organization_id=org_live, byok_config=byok)
        assert ent_prod_ok.is_allowed is True
        assert ent_prod_ok.mode == InferenceEntitlementMode.PAID_BYOK

        ent_prod_cross_env = await resolve_organization_llm_entitlement(db, organization_id=org_test, byok_config=byok)
        assert ent_prod_cross_env.is_allowed is False
        assert ent_prod_cross_env.block_reason == EntitlementBlockReason.SUBSCRIPTION_NOT_FOUND
