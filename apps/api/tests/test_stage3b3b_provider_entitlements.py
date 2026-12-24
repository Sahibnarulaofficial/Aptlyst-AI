"""Stage 3B.3-B tests: Organization-scoped provider entitlements and trial/paid isolation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.public_chatbots import _map_orchestrator_error_to_public_message
from app.models.billing import OrganizationBillingPeriod
from app.models.chatbot import Chatbot, ChatbotStatus
from app.models.conversation import Conversation, ConversationStatus, Message, MessageSenderType
from app.models.subscription import Subscription, SubscriptionStatus
from app.schemas.conversation import GenerationStatus
from app.services.billing.pricing import GROQ_GPT_OSS_120B_PRICING, MOCK_GPT_4O_MINI_PRICING
from app.services.llm.base import BaseLLMProvider, LLMProviderError, LLMResponse, LLMUsage
from app.services.llm.entitlements import (
    BYOKProviderConfig,
    EntitlementBlockReason,
    InferenceEntitlementMode,
    TrialCreditStatus,
    resolve_organization_llm_entitlement,
    resolve_provider_for_entitlement,
)
from app.services.llm.groq import GroqProvider
from app.services.llm.orchestrator import (
    OrchestrationResult,
    OrchestratorErrorCode,
    orchestrate_assistant_reply,
)
from tests.test_public_chat_orchestration import _create_test_environment


class _EntitlementMockSession:
    """Minimal async session double returning billing periods and subscriptions."""

    def __init__(
        self,
        *,
        billing_period: OrganizationBillingPeriod | None = None,
        subscriptions: list[Subscription] | None = None,
    ) -> None:
        self.billing_period = billing_period
        self.subscriptions = subscriptions or []

    async def execute(self, stmt: object):
        sql_str = str(stmt)
        res = MagicMock()
        if "subscriptions" in sql_str:
            res.scalars.return_value.all.return_value = list(self.subscriptions)
            return res
        res.scalar_one_or_none.return_value = self.billing_period
        return res


def _make_period(
    org_id: uuid.UUID,
    *,
    plan_tier: str = "free",
    is_active: bool = True,
    is_blocked: bool = False,
    now: datetime | None = None,
    end_delta: timedelta = timedelta(days=7),
) -> OrganizationBillingPeriod:
    t = now or datetime.now(timezone.utc)
    return OrganizationBillingPeriod(
        id=uuid.uuid4(),
        organization_id=org_id,
        plan_tier=plan_tier,
        period_start=t - timedelta(days=1),
        period_end=t + end_delta,
        monthly_token_quota=100_000,
        tokens_used=0,
        tokens_reserved=0,
        cost_micros_used=0,
        cost_micros_reserved=0,
        is_active=is_active,
        is_blocked=is_blocked,
    )


def _make_subscription(
    org_id: uuid.UUID,
    *,
    status: SubscriptionStatus,
    plan_tier: str = "starter",
    environment: str = "test",
    now: datetime | None = None,
    end_delta: timedelta = timedelta(days=30),
    past_due_since: datetime | None = None,
) -> Subscription:
    t = now or datetime.now(timezone.utc)
    return Subscription(
        id=uuid.uuid4(),
        organization_id=org_id,
        provider="razorpay",
        provider_customer_id=f"cust_{org_id.hex[:8]}",
        provider_subscription_id=f"sub_{org_id.hex[:8]}",
        merchant_account_id="acc_test",
        environment=environment,
        status=status,
        plan_tier=plan_tier,
        current_period_start=t - timedelta(days=1),
        current_period_end=t + end_delta,
        past_due_since=past_due_since,
    )


# ===========================================================================
# 1. Entitlement Unit Tests (All 12 Required Cases)
# ===========================================================================


@pytest.mark.asyncio
async def test_active_trial_grants_groq_only() -> None:
    org_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    bp = _make_period(org_id, plan_tier="free", now=now)
    sub = _make_subscription(org_id, status=SubscriptionStatus.trialing, plan_tier="free", now=now, end_delta=timedelta(days=6))
    db = _EntitlementMockSession(billing_period=bp, subscriptions=[sub])

    ent = await resolve_organization_llm_entitlement(
        db,  # type: ignore[arg-type]
        organization_id=org_id,
        trial_credit_status=TrialCreditStatus.AVAILABLE,
        now=now,
    )
    assert ent.is_allowed is True
    assert ent.mode == InferenceEntitlementMode.TRIAL_GROQ
    assert ent.permitted_providers == frozenset({"groq"})
    assert ent.is_trial is True
    assert ent.is_paid is False


@pytest.mark.asyncio
async def test_expired_trial_is_blocked() -> None:
    org_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    bp = _make_period(org_id, plan_tier="free", now=now, end_delta=timedelta(days=1))
    expired_sub = _make_subscription(
        org_id,
        status=SubscriptionStatus.trialing,
        plan_tier="free",
        now=now,
        end_delta=timedelta(seconds=-1),
    )
    db = _EntitlementMockSession(billing_period=bp, subscriptions=[expired_sub])

    ent = await resolve_organization_llm_entitlement(
        db,  # type: ignore[arg-type]
        organization_id=org_id,
        trial_credit_status=TrialCreditStatus.AVAILABLE,
        now=now,
    )
    assert ent.is_allowed is False
    assert ent.mode == InferenceEntitlementMode.BLOCKED
    assert ent.block_reason == EntitlementBlockReason.TRIAL_EXPIRED


@pytest.mark.asyncio
async def test_exhausted_and_unknown_trial_credits_are_blocked() -> None:
    org_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    bp = _make_period(org_id, plan_tier="free", now=now)
    db = _EntitlementMockSession(billing_period=bp)

    ent_exhausted = await resolve_organization_llm_entitlement(
        db,  # type: ignore[arg-type]
        organization_id=org_id,
        trial_credit_status=TrialCreditStatus.EXHAUSTED,
        now=now,
    )
    assert ent_exhausted.mode == InferenceEntitlementMode.BLOCKED
    assert ent_exhausted.block_reason == EntitlementBlockReason.TRIAL_CREDITS_EXHAUSTED

    for unknown_val in (None, TrialCreditStatus.UNKNOWN):
        ent_unknown = await resolve_organization_llm_entitlement(
            db,  # type: ignore[arg-type]
            organization_id=org_id,
            trial_credit_status=unknown_val,
            now=now,
        )
        assert ent_unknown.mode == InferenceEntitlementMode.BLOCKED
        assert ent_unknown.block_reason == EntitlementBlockReason.TRIAL_CREDITS_UNKNOWN


@pytest.mark.asyncio
async def test_active_paid_subscription_with_and_without_byok() -> None:
    org_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    bp = _make_period(org_id, plan_tier="starter", now=now)
    sub = _make_subscription(org_id, status=SubscriptionStatus.active, plan_tier="starter", now=now)
    db = _EntitlementMockSession(billing_period=bp, subscriptions=[sub])

    # Without BYOK -> blocked
    ent_no_byok = await resolve_organization_llm_entitlement(
        db,  # type: ignore[arg-type]
        organization_id=org_id,
        byok_config=None,
        now=now,
    )
    assert ent_no_byok.mode == InferenceEntitlementMode.BLOCKED
    assert ent_no_byok.block_reason == EntitlementBlockReason.BYOK_PROVIDER_NOT_CONFIGURED
    assert ent_no_byok.is_paid is True

    # With valid BYOK -> PAID_BYOK (Groq excluded)
    ent_byok = await resolve_organization_llm_entitlement(
        db,  # type: ignore[arg-type]
        organization_id=org_id,
        byok_config=BYOKProviderConfig(provider_name="openai", model_name="gpt-4o-mini", has_valid_key=True),
        now=now,
    )
    assert ent_byok.mode == InferenceEntitlementMode.PAID_BYOK
    assert ent_byok.permitted_providers == frozenset({"openai", "gemini", "claude"})
    assert "groq" not in ent_byok.permitted_providers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_status",
    [SubscriptionStatus.canceled, SubscriptionStatus.paused, SubscriptionStatus.unpaid],
)
async def test_cancelled_and_suspended_subscriptions_are_blocked(bad_status: SubscriptionStatus) -> None:
    org_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    bp = _make_period(org_id, plan_tier="growth", now=now)
    sub = _make_subscription(org_id, status=bad_status, plan_tier="growth", now=now)
    db = _EntitlementMockSession(billing_period=bp, subscriptions=[sub])

    ent = await resolve_organization_llm_entitlement(
        db,  # type: ignore[arg-type]
        organization_id=org_id,
        byok_config=BYOKProviderConfig(provider_name="openai", model_name="gpt-4o-mini", has_valid_key=True),
        now=now,
    )
    assert ent.mode == InferenceEntitlementMode.BLOCKED
    assert ent.block_reason == EntitlementBlockReason.SUBSCRIPTION_INACTIVE


@pytest.mark.asyncio
async def test_missing_org_tenant_mismatch_and_unknown_state_fail_closed() -> None:
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    now = datetime.now(timezone.utc)
    bp_a = _make_period(org_a, plan_tier="free", now=now)
    db = _EntitlementMockSession(billing_period=bp_a)

    ent_missing = await resolve_organization_llm_entitlement(db, organization_id=None, now=now)  # type: ignore[arg-type]
    assert ent_missing.block_reason == EntitlementBlockReason.MISSING_ORGANIZATION_CONTEXT

    ent_mismatch = await resolve_organization_llm_entitlement(
        db,  # type: ignore[arg-type]
        organization_id=org_a,
        expected_tenant_org_id=org_b,
        trial_credit_status=TrialCreditStatus.AVAILABLE,
        now=now,
    )
    assert ent_mismatch.block_reason == EntitlementBlockReason.TENANT_MISMATCH

    bp_blank = _make_period(org_a, plan_tier="   ", now=now)
    ent_unknown = await resolve_organization_llm_entitlement(
        _EntitlementMockSession(billing_period=bp_blank),  # type: ignore[arg-type]
        organization_id=org_a,
        now=now,
    )
    assert ent_unknown.block_reason == EntitlementBlockReason.UNKNOWN_SUBSCRIPTION_STATE


@pytest.mark.asyncio
async def test_unsupported_and_cross_mode_providers_are_blocked() -> None:
    org_id = uuid.uuid4()
    now = datetime.now(timezone.utc)

    # Trial org requesting OpenAI -> blocked
    bp_trial = _make_period(org_id, plan_tier="free", now=now)
    ent_trial_openai = await resolve_organization_llm_entitlement(
        _EntitlementMockSession(billing_period=bp_trial),  # type: ignore[arg-type]
        organization_id=org_id,
        trial_credit_status=TrialCreditStatus.AVAILABLE,
        requested_provider="openai",
        now=now,
    )
    assert ent_trial_openai.block_reason == EntitlementBlockReason.UNSUPPORTED_PROVIDER

    # Paid org requesting Groq -> blocked
    bp_paid = _make_period(org_id, plan_tier="agency", now=now)
    sub_paid = _make_subscription(org_id, status=SubscriptionStatus.active, plan_tier="agency", now=now)
    ent_paid_groq = await resolve_organization_llm_entitlement(
        _EntitlementMockSession(billing_period=bp_paid, subscriptions=[sub_paid]),  # type: ignore[arg-type]
        organization_id=org_id,
        byok_config=BYOKProviderConfig(provider_name="claude", model_name="claude-3-5-sonnet", has_valid_key=True),
        requested_provider="groq",
        now=now,
    )
    assert ent_paid_groq.block_reason == EntitlementBlockReason.UNSUPPORTED_PROVIDER


# ===========================================================================
# 2. Orchestration & No-Fallback Integration Tests
# ===========================================================================


@pytest.mark.asyncio
async def test_orchestrator_paid_org_cannot_use_groq_or_bypass_byok() -> None:
    """Paid organization must never dispatch Groq, even if settings.llm_provider='groq'."""
    bot, conv, bp, db, _ = _create_test_environment()
    bp.plan_tier = "starter"
    now = datetime.now(timezone.utc)
    sub = _make_subscription(bot.organization_id, status=SubscriptionStatus.active, plan_tier="starter", now=now)
    db.add(sub)

    msg = Message(
        id=uuid.uuid4(),
        conversation_id=conv.id,
        sender_type=MessageSenderType.visitor,
        content="Hello from paid org",
    )
    db.messages[msg.id] = msg

    with patch("app.services.llm.orchestrator.settings") as orch_settings, \
         patch("app.services.llm.orchestrator.get_llm_provider") as mock_global_factory:
        orch_settings.llm_provider = "groq"
        orch_settings.llm_model = "openai/gpt-oss-120b"
        orch_settings.environment = "test"
        orch_settings.billing_grace_period_days = 7

        res = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=msg,
            pricing=GROQ_GPT_OSS_120B_PRICING,
            now=now,
        )

    assert res.status == GenerationStatus.failed
    assert res.error_code == OrchestratorErrorCode.BYOK_NOT_CONFIGURED
    mock_global_factory.assert_not_called()
    assert len(db.attempts) == 0
    assert len(db.reservations) == 0


@pytest.mark.asyncio
async def test_orchestrator_trial_org_reaches_groq_when_credits_available_and_blocks_on_exhaustion() -> None:
    """Active trial dispatches Groq only when credits are AVAILABLE, and blocks when EXHAUSTED."""
    bot, conv, bp, db, _ = _create_test_environment()
    bp.plan_tier = "free"
    bp.hard_spending_cap_micros = 100_000
    now = datetime.now(timezone.utc)
    msg1 = Message(
        id=uuid.uuid4(),
        conversation_id=conv.id,
        sender_type=MessageSenderType.visitor,
        content="Trial ok",
    )
    db.messages[msg1.id] = msg1

    class FakeGroq(GroqProvider):
        async def generate_reply(self, *args, **kwargs) -> LLMResponse:
            return LLMResponse(
                content="Groq trial reply",
                model="openai/gpt-oss-120b",
                usage=LLMUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                latency_ms=10,
            )

    with patch("app.services.llm.orchestrator.settings") as orch_settings, \
         patch("app.services.llm.entitlements.settings") as ent_settings, \
         patch("app.services.llm.entitlements.GroqProvider", side_effect=lambda api_key, model_name: FakeGroq(api_key=api_key, model_name=model_name)):
        for s in (orch_settings, ent_settings):
            s.llm_provider = "groq"
            s.llm_model = "openai/gpt-oss-120b"
            s.llm_max_context_messages = 10
            s.llm_temperature = 0.7
            s.llm_max_output_tokens = 1000
            s.llm_timeout_seconds = 10.0
            s.environment = "test"
            s.groq_api_key.get_secret_value.return_value = "gsk_test_key"

        res_ok = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=msg1,
            pricing=GROQ_GPT_OSS_120B_PRICING,
            trial_credit_status=TrialCreditStatus.AVAILABLE,
            now=now,
        )
        assert res_ok.status == GenerationStatus.completed
        assert res_ok.attempt is not None
        assert res_ok.attempt.provider == "groq"

        msg2 = Message(
            id=uuid.uuid4(),
            conversation_id=conv.id,
            sender_type=MessageSenderType.visitor,
            content="Trial exhausted",
        )
        db.messages[msg2.id] = msg2
        res_exhausted = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=msg2,
            pricing=GROQ_GPT_OSS_120B_PRICING,
            trial_credit_status=TrialCreditStatus.EXHAUSTED,
            now=now,
        )
        assert res_exhausted.status == GenerationStatus.failed
        assert res_exhausted.error_code == OrchestratorErrorCode.TRIAL_CREDITS_EXHAUSTED


@pytest.mark.asyncio
async def test_paid_byok_provider_failure_never_falls_back_to_groq() -> None:
    """When a paid BYOK provider fails, orchestrator must fail/quarantine and never invoke Groq."""
    bot, conv, bp, db, _ = _create_test_environment()
    bp.plan_tier = "pro"
    now = datetime.now(timezone.utc)
    sub = _make_subscription(bot.organization_id, status=SubscriptionStatus.active, plan_tier="pro", now=now)
    db.add(sub)

    msg = Message(
        id=uuid.uuid4(),
        conversation_id=conv.id,
        sender_type=MessageSenderType.visitor,
        content="BYOK fail test",
    )
    db.messages[msg.id] = msg

    class FailingOpenAI(BaseLLMProvider):
        provider_name = "openai"

        async def generate_reply(self, *args, **kwargs) -> LLMResponse:
            raise LLMProviderError("OpenAI auth failed", status_code=401, is_definite_rejection=True)

    with patch("app.services.llm.orchestrator.settings") as orch_settings, \
         patch("app.services.llm.orchestrator.get_llm_provider") as mock_global:
        orch_settings.llm_provider = "groq"
        orch_settings.llm_model = "gpt-4o-mini"
        orch_settings.llm_max_context_messages = 10
        orch_settings.llm_temperature = 0.7
        orch_settings.llm_max_output_tokens = 1000
        orch_settings.llm_timeout_seconds = 10.0
        orch_settings.environment = "test"
        orch_settings.billing_grace_period_days = 7

        from app.services.billing.pricing import ModelPricing

        test_openai_pricing = ModelPricing(
            model_name="gpt-4o-mini",
            pricing_version="test-openai-byok-v1",
            input_rate_micros_per_million=150_000,
            output_rate_micros_per_million=600_000,
            max_input_tokens=16_000,
            max_output_tokens=2_000,
        )
        res = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=msg,
            pricing=test_openai_pricing,
            byok_config=BYOKProviderConfig(provider_name="openai", model_name="gpt-4o-mini", has_valid_key=True),
            byok_provider_factory=lambda _cfg: FailingOpenAI(),
            now=now,
        )

    assert res.status == GenerationStatus.failed
    assert res.error_code == OrchestratorErrorCode.PROVIDER_ERROR
    assert res.attempt is not None
    assert res.attempt.provider == "openai"
    mock_global.assert_not_called()


def test_public_error_mapping_sanitizes_entitlement_errors() -> None:
    for code in (
        OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED,
        OrchestratorErrorCode.BYOK_NOT_CONFIGURED,
        OrchestratorErrorCode.TRIAL_EXPIRED,
        OrchestratorErrorCode.TRIAL_CREDITS_EXHAUSTED,
    ):
        msg = _map_orchestrator_error_to_public_message(
            OrchestrationResult(status=GenerationStatus.failed, error_code=code, error_message="internal secret details")
        )
        assert "internal secret" not in msg
        assert "organization service limits" in msg


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runtime_env", "sub_env", "expected_allowed"),
    [
        # Production requires strictly 'live'
        ("production", "live", True),
        ("production", "test", False),
        ("production", None, False),
        ("production", "", False),
        ("production", "legacy", False),
        # Non-production requires strictly 'test'
        ("test", "test", True),
        ("test", "live", False),
        ("test", "legacy", False),
        ("test", "arbitrary_unknown", False),
        ("test", None, False),
        ("test", "   ", False),
        # Unknown runtime environment fails closed
        ("unknown_env", "test", False),
    ],
)
async def test_resolve_entitlement_adr006_environment_matrix(
    monkeypatch: pytest.MonkeyPatch,
    runtime_env: str,
    sub_env: str | None,
    expected_allowed: bool,
) -> None:
    """Enforce strict ADR-006 provenance matching in resolve_organization_llm_entitlement."""
    import app.services.llm.entitlements as ent_mod

    monkeypatch.setattr(ent_mod.settings, "environment", runtime_env)
    org_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    bp = _make_period(org_id, plan_tier="starter", now=now)
    sub = _make_subscription(org_id, status=SubscriptionStatus.active, environment="placeholder", now=now)
    sub.environment = sub_env  # type: ignore[assignment]
    db = _EntitlementMockSession(billing_period=bp, subscriptions=[sub])

    ent = await resolve_organization_llm_entitlement(
        db,  # type: ignore[arg-type]
        organization_id=org_id,
        byok_config=BYOKProviderConfig(provider_name="openai", model_name="gpt-4o-mini", has_valid_key=True),
        now=now,
    )
    assert ent.is_allowed is expected_allowed
    if expected_allowed:
        assert ent.mode == InferenceEntitlementMode.PAID_BYOK
    else:
        assert ent.mode == InferenceEntitlementMode.BLOCKED
