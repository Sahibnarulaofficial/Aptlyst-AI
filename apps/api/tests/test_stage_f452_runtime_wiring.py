"""End-to-end offline runtime wiring tests for Stage F.4.5.2.

Exercises the REAL `orchestrate_assistant_reply(...)` call graph (and verifies
feature-flag fail-closed handling on `public_chatbots.py`):
- `resolve_chatbot_authorized_provider`
- `execute_byok_accounting_bypass`
- `execute_non_streaming_managed_gemini_turn`
- `CreditCoordinator.{reserve_for_turn, settle_turn, release_on_definite_failure, quarantine_uncertain_outcome}`
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest

from app.models.generation import GenerationTaskStatus
from app.schemas.conversation import GenerationStatus
from app.services.billing.credit_conversion import CreditRateSchedule
from app.services.billing.credit_coordinator import (
    BYOK_PRICING_VERSION,
    BYOK_PROVIDER_COST_STATUS,
    CoordinatorOutcomeStatus,
    CreditCoordinator,
)
from app.services.billing.credit_ledger.contract import (
    CreditAccountRecord,
    VerifiedTenantContext,
)
from app.services.billing.pricing import ModelPricing
from app.services.llm.base import (
    LLMProviderError,
    LLMResponse,
    LLMTimeoutError,
    LLMUsage,
)
from app.services.llm.entitlements import (
    BYOKProviderConfig,
    InferenceEntitlementMode,
    ManagedGeminiConfig,
    OrganizationEntitlement,
    TRIAL_ALLOWED_PROVIDERS,
)
from app.services.llm.managed_turn import ManagedTurnStatus
from app.services.llm.orchestrator import (
    OrchestratorErrorCode,
    orchestrate_assistant_reply,
)
from tests.test_public_chat_orchestration import _create_test_environment


def _active_schedule(*, is_active: bool = True) -> CreditRateSchedule:
    return CreditRateSchedule(
        model_name="gemini-test-model",
        pricing_version="test-pricing-v1",
        conversion_version="test-conv-v1",
        input_rate_micros_per_million=1_500_000,
        cached_input_rate_micros_per_million=75_000,
        output_rate_micros_per_million=7_500_000,
        thinking_billed_as_output=True,
        is_active=is_active,
    )


def _credit_account(org_id: uuid.UUID, period_id: uuid.UUID, granted: int = 1_000_000) -> CreditAccountRecord:
    ts = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)
    return CreditAccountRecord(
        id=uuid.uuid4(),
        organization_id=org_id,
        billing_period_id=period_id,
        pool_type="included",
        status="active",
        granted_credits=granted,
        consumed_credits=0,
        reserved_credits=0,
        expired_credits=0,
        absorbed_overrun_credits=0,
        created_at=ts,
        updated_at=ts,
    )


def _managed_ent(org_id: uuid.UUID) -> OrganizationEntitlement:
    return OrganizationEntitlement(
        mode=InferenceEntitlementMode.PAID_MANAGED_GEMINI,
        organization_id=org_id,
        permitted_providers=frozenset({"gemini"}),
        is_paid=True,
        managed_gemini_config=ManagedGeminiConfig(model_name="gemini-test-model"),
    )


def _coord_with_events(
    accounts: list[CreditAccountRecord],
    events: list[str],
) -> tuple[CreditCoordinator, MagicMock]:
    client = MagicMock()
    client.list_credit_accounts = AsyncMock(return_value=accounts)

    async def _reserve(**kwargs):
        events.append("reserve")
        return MagicMock()

    async def _consume(**kwargs):
        events.append("consume")
        return MagicMock()

    async def _release(**kwargs):
        events.append("release")
        return MagicMock()

    async def _overrun(**kwargs):
        events.append("overrun")
        return MagicMock()

    client.reserve_credits = AsyncMock(side_effect=_reserve)
    client.consume_credits = AsyncMock(side_effect=_consume)
    client.release_credits = AsyncMock(side_effect=_release)
    client.record_overrun = AsyncMock(side_effect=_overrun)
    return CreditCoordinator(client=client), client


def _make_provider(
    name: str,
    model: str,
    *,
    events: list[str] | None = None,
    response: LLMResponse | None = None,
    exc: Exception | None = None,
) -> MagicMock:
    p = MagicMock()
    p.provider_name = name
    p.model_name = model

    async def _gen(**kwargs):
        if events is not None:
            events.append(f"provider:{name}")
        if exc is not None:
            raise exc
        return response

    p.generate_reply = AsyncMock(side_effect=_gen)
    return p


def _add_visitor_msg(db, conv_id: uuid.UUID, content: str = "Hello"):
    from app.models.conversation import Message, MessageSenderType

    msg = Message(
        id=uuid.uuid4(),
        conversation_id=conv_id,
        sender_type=MessageSenderType.visitor,
        content=content,
        created_at=datetime.now(timezone.utc),
    )
    db.messages[msg.id] = msg
    return msg


def _byok_pricing(model: str = "gpt-4o-mini") -> ModelPricing:
    return ModelPricing(
        model_name=model,
        pricing_version="byok-test-v1",
        input_rate_micros_per_million=150_000,
        output_rate_micros_per_million=600_000,
        max_input_tokens=16384,
        max_output_tokens=1000,
    )


@pytest.mark.asyncio
async def test_f452_free_trial_reaches_groq_without_credit_deductions() -> None:
    bot, conv, bp, db, _ = _create_test_environment()
    msg = _add_visitor_msg(db, conv.id, "Trial question")
    events: list[str] = []
    coord, client = _coord_with_events([_credit_account(bot.organization_id, bp.id)], events)
    groq_resp = LLMResponse(
        content="Trial reply",
        model="openai/gpt-oss-120b",
        usage=LLMUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )
    groq_provider = _make_provider("groq", "openai/gpt-oss-120b", events=events, response=groq_resp)
    trial_ent = OrganizationEntitlement(
        mode=InferenceEntitlementMode.TRIAL_GROQ,
        organization_id=bot.organization_id,
        permitted_providers=TRIAL_ALLOWED_PROVIDERS,
        is_trial=True,
    )

    with patch("app.services.llm.orchestrator.settings") as s, patch(
        "app.services.llm.orchestrator.resolve_organization_llm_entitlement",
        new=AsyncMock(return_value=trial_ent),
    ):
        s.environment = "test"
        s.llm_provider = "groq"
        s.llm_model = "openai/gpt-oss-120b"
        s.llm_max_context_messages = 10
        s.llm_temperature = 0.7
        s.llm_max_output_tokens = 1000
        s.llm_timeout_seconds = 10.0
        s.managed_gemini_runtime_enabled = False
        s.credit_ledger_enabled = False

        res = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=msg,
            provider=groq_provider,
            expected_tenant_org_id=bot.organization_id,
            credit_coordinator=coord,
        )

    assert res.status == GenerationStatus.completed
    assert res.reply_message is not None and res.reply_message.content == "Trial reply"
    assert res.managed_turn_outcome is None
    assert res.byok_accounting is None
    assert events == ["provider:groq"]
    assert client.reserve_credits.await_count == 0
    assert client.consume_credits.await_count == 0


@pytest.mark.asyncio
async def test_f452_byok_reaches_selected_provider_with_zero_credit_debit() -> None:
    bot, conv, bp, db, _ = _create_test_environment()
    msg = _add_visitor_msg(db, conv.id, "BYOK question")
    events: list[str] = []
    coord, client = _coord_with_events([_credit_account(bot.organization_id, bp.id)], events)
    openai_resp = LLMResponse(
        content="BYOK reply",
        model="gpt-4o-mini",
        usage=LLMUsage(prompt_tokens=20, completion_tokens=10, total_tokens=30),
    )
    openai_provider = _make_provider("openai", "gpt-4o-mini", events=events, response=openai_resp)
    byok_ent = OrganizationEntitlement(
        mode=InferenceEntitlementMode.PAID_BYOK,
        organization_id=bot.organization_id,
        permitted_providers=frozenset({"openai"}),
        is_paid=True,
        byok_config=BYOKProviderConfig(provider_name="openai", model_name="gpt-4o-mini", has_valid_key=True),
    )

    with patch("app.services.llm.orchestrator.settings") as s, patch(
        "app.services.llm.orchestrator.resolve_organization_llm_entitlement",
        new=AsyncMock(return_value=byok_ent),
    ):
        s.environment = "test"
        s.llm_provider = "mock"
        s.llm_model = "gpt-4o-mini"
        s.llm_max_context_messages = 10
        s.llm_temperature = 0.7
        s.llm_max_output_tokens = 1000
        s.llm_timeout_seconds = 10.0
        s.managed_gemini_runtime_enabled = False
        s.credit_ledger_enabled = False

        res = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=msg,
            provider=openai_provider,
            pricing=_byok_pricing("gpt-4o-mini"),
            expected_tenant_org_id=bot.organization_id,
            credit_coordinator=coord,
        )

    assert res.status == GenerationStatus.completed
    assert res.reply_message is not None and res.reply_message.content == "BYOK reply"
    assert res.byok_accounting is not None
    assert res.byok_accounting.status == CoordinatorOutcomeStatus.BYOK_NO_DEBIT
    assert res.byok_accounting.provider_cost_status == BYOK_PROVIDER_COST_STATUS
    assert res.byok_accounting.pricing_version == BYOK_PRICING_VERSION
    assert res.byok_accounting.credits_reserved == 0
    assert res.byok_accounting.credits_consumed == 0
    assert client.reserve_credits.await_count == 0
    assert client.consume_credits.await_count == 0
    assert events == ["provider:openai"]


@pytest.mark.asyncio
async def test_f452_managed_gemini_full_lifecycle_and_duplicate_replay() -> None:
    bot, conv, bp, db, _ = _create_test_environment()
    msg = _add_visitor_msg(db, conv.id, "Managed Gemini question")
    events: list[str] = []
    coord, client = _coord_with_events([_credit_account(bot.organization_id, bp.id, 1_000_000)], events)
    gem_resp = LLMResponse(
        content="Managed reply",
        model="gemini-test-model",
        usage=LLMUsage(prompt_tokens=500, completion_tokens=0, total_tokens=500),
    )
    gem_provider = _make_provider("gemini", "gemini-test-model", events=events, response=gem_resp)
    tenant = VerifiedTenantContext(organization_id=bot.organization_id, source="chatbot_owner_verified")

    with patch("app.services.llm.orchestrator.settings") as s, patch(
        "app.services.llm.orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), gem_provider)),
    ) as resolver_mock:
        s.environment = "test"
        s.llm_provider = "mock"
        s.llm_model = "gemini-test-model"
        s.llm_max_context_messages = 10
        s.llm_temperature = 0.7
        s.llm_max_output_tokens = 1000
        s.llm_timeout_seconds = 10.0
        s.managed_gemini_runtime_enabled = True
        s.credit_ledger_enabled = True

        res = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=msg,
            expected_tenant_org_id=bot.organization_id,
            credit_coordinator=coord,
            credit_rate_schedule=_active_schedule(is_active=True),
            reservation_micro_credits=200_000,
            tenant_context=tenant,
        )
        # Duplicate request MUST replay without double-consuming credits or calling provider again
        replay = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=msg,
            expected_tenant_org_id=bot.organization_id,
            credit_coordinator=coord,
            credit_rate_schedule=_active_schedule(is_active=True),
            reservation_micro_credits=200_000,
            tenant_context=tenant,
        )

    assert resolver_mock.await_count == 1
    assert res.status == GenerationStatus.completed
    assert res.reply_message is not None and res.reply_message.content == "Managed reply"
    assert res.managed_turn_outcome is not None
    assert res.managed_turn_outcome.status == ManagedTurnStatus.COMPLETED
    assert res.managed_turn_outcome.settlement is not None
    assert res.managed_turn_outcome.settlement.consumed_micro_credits == 62_500
    assert res.managed_turn_outcome.settlement.released_micro_credits == 137_500
    # Strict ordering: reserve BEFORE provider, consume/release AFTER provider
    assert events == ["reserve", "provider:gemini", "consume", "release"]
    assert replay.status == GenerationStatus.completed
    assert replay.is_idempotent_replay is True
    assert client.reserve_credits.await_count == 1
    assert client.consume_credits.await_count == 1
    assert gem_provider.generate_reply.await_count == 1


@pytest.mark.asyncio
async def test_f452_managed_gemini_definite_failure_timeout_and_missing_usage() -> None:
    bot, conv, bp, db, _ = _create_test_environment()
    tenant = VerifiedTenantContext(organization_id=bot.organization_id, source="chatbot_owner_verified")

    # 1. Definite rejection -> release reservation
    m1 = _add_visitor_msg(db, conv.id, "def")
    ev1: list[str] = []
    c1, cl1 = _coord_with_events([_credit_account(bot.organization_id, bp.id)], ev1)
    p1 = _make_provider(
        "gemini",
        "gemini-test-model",
        events=ev1,
        exc=LLMProviderError("bad req", status_code=400, is_definite_rejection=True),
    )
    with patch("app.services.llm.orchestrator.settings") as s, patch(
        "app.services.llm.orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), p1)),
    ):
        s.environment = "test"
        s.llm_provider = "mock"
        s.llm_model = "gemini-test-model"
        s.llm_max_context_messages = 10
        s.llm_temperature = 0.7
        s.llm_max_output_tokens = 1000
        s.llm_timeout_seconds = 10.0
        s.managed_gemini_runtime_enabled = True
        s.credit_ledger_enabled = True

        r1 = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=m1,
            expected_tenant_org_id=bot.organization_id,
            credit_coordinator=c1,
            credit_rate_schedule=_active_schedule(),
            reservation_micro_credits=50_000,
            tenant_context=tenant,
        )
    assert r1.status == GenerationStatus.failed
    assert r1.error_code == OrchestratorErrorCode.PROVIDER_ERROR
    assert ev1 == ["reserve", "provider:gemini", "release"]
    assert cl1.release_credits.await_count == 1

    # 2. Timeout -> retain reservation & quarantine task
    m2 = _add_visitor_msg(db, conv.id, "timeout")
    ev2: list[str] = []
    c2, cl2 = _coord_with_events([_credit_account(bot.organization_id, bp.id)], ev2)
    p2 = _make_provider("gemini", "gemini-test-model", events=ev2, exc=LLMTimeoutError("timeout"))
    with patch("app.services.llm.orchestrator.settings") as s, patch(
        "app.services.llm.orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), p2)),
    ):
        s.environment = "test"
        s.llm_provider = "mock"
        s.llm_model = "gemini-test-model"
        s.llm_max_context_messages = 10
        s.llm_temperature = 0.7
        s.llm_max_output_tokens = 1000
        s.llm_timeout_seconds = 10.0
        s.managed_gemini_runtime_enabled = True
        s.credit_ledger_enabled = True

        r2 = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=m2,
            expected_tenant_org_id=bot.organization_id,
            credit_coordinator=c2,
            credit_rate_schedule=_active_schedule(),
            reservation_micro_credits=50_000,
            tenant_context=tenant,
        )
    assert r2.status == GenerationStatus.failed
    assert r2.error_code == OrchestratorErrorCode.TASK_QUARANTINED
    assert r2.task is not None and r2.task.status == GenerationTaskStatus.reconciliation_needed
    assert cl2.release_credits.await_count == 0

    # 3. Missing usage -> retain reservation for reconciliation
    m3 = _add_visitor_msg(db, conv.id, "missing usage")
    ev3: list[str] = []
    c3, cl3 = _coord_with_events([_credit_account(bot.organization_id, bp.id)], ev3)
    p3 = _make_provider(
        "gemini",
        "gemini-test-model",
        events=ev3,
        response=LLMResponse.model_construct(content="hi", model="gemini-test-model", usage=None),
    )
    with patch("app.services.llm.orchestrator.settings") as s, patch(
        "app.services.llm.orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), p3)),
    ):
        s.environment = "test"
        s.llm_provider = "mock"
        s.llm_model = "gemini-test-model"
        s.llm_max_context_messages = 10
        s.llm_temperature = 0.7
        s.llm_max_output_tokens = 1000
        s.llm_timeout_seconds = 10.0
        s.managed_gemini_runtime_enabled = True
        s.credit_ledger_enabled = True

        r3 = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=m3,
            expected_tenant_org_id=bot.organization_id,
            credit_coordinator=c3,
            credit_rate_schedule=_active_schedule(),
            reservation_micro_credits=50_000,
            tenant_context=tenant,
        )
    assert r3.status == GenerationStatus.failed
    assert r3.error_code == OrchestratorErrorCode.SETTLEMENT_FAILED
    assert r3.task is not None and r3.task.status == GenerationTaskStatus.reconciliation_needed
    assert cl3.release_credits.await_count == 0
    assert cl3.consume_credits.await_count == 0


@pytest.mark.asyncio
async def test_f452_inactive_pricing_non_boolean_flags_and_tenant_mismatch_fail_closed() -> None:
    bot, conv, bp, db, _ = _create_test_environment()
    other_org = uuid.uuid4()
    tenant = VerifiedTenantContext(organization_id=bot.organization_id, source="chatbot_owner_verified")
    events: list[str] = []
    coord, client = _coord_with_events([_credit_account(bot.organization_id, bp.id)], events)
    gem_provider = _make_provider("gemini", "gemini-test-model", events=events)

    # 1. Inactive schedule fails closed before provider or ledger call
    m1 = _add_visitor_msg(db, conv.id, "inactive")
    with patch("app.services.llm.orchestrator.settings") as s, patch(
        "app.services.llm.orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), gem_provider)),
    ):
        s.environment = "test"
        s.llm_provider = "mock"
        s.llm_model = "gemini-test-model"
        s.llm_max_context_messages = 10
        s.llm_temperature = 0.7
        s.llm_max_output_tokens = 1000
        s.llm_timeout_seconds = 10.0
        s.managed_gemini_runtime_enabled = True
        s.credit_ledger_enabled = True

        r_inact = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=m1,
            expected_tenant_org_id=bot.organization_id,
            credit_coordinator=coord,
            credit_rate_schedule=_active_schedule(is_active=False),
            reservation_micro_credits=50_000,
            tenant_context=tenant,
        )
    assert r_inact.status == GenerationStatus.failed
    assert r_inact.error_code == OrchestratorErrorCode.MANAGED_GEMINI_NOT_CONFIGURED
    assert client.reserve_credits.await_count == 0
    assert gem_provider.generate_reply.await_count == 0

    # 2. Non-boolean credit_ledger_enabled ("true") fails closed!
    m2 = _add_visitor_msg(db, conv.id, "nonbool")
    with patch("app.services.llm.orchestrator.settings") as s, patch(
        "app.services.llm.orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), gem_provider)),
    ):
        s.environment = "test"
        s.llm_provider = "mock"
        s.llm_model = "gemini-test-model"
        s.llm_max_context_messages = 10
        s.llm_temperature = 0.7
        s.llm_max_output_tokens = 1000
        s.llm_timeout_seconds = 10.0
        s.managed_gemini_runtime_enabled = True
        s.credit_ledger_enabled = "true"  # type: ignore[assignment]

        r_nb = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=m2,
            expected_tenant_org_id=bot.organization_id,
            credit_coordinator=coord,
            credit_rate_schedule=_active_schedule(is_active=True),
            reservation_micro_credits=50_000,
            tenant_context=tenant,
        )
    assert r_nb.status == GenerationStatus.failed
    assert r_nb.error_code == OrchestratorErrorCode.MANAGED_GEMINI_NOT_CONFIGURED
    assert client.reserve_credits.await_count == 0

    # 3. Cross-tenant expected_tenant_org_id rejected immediately
    m3 = _add_visitor_msg(db, conv.id, "mismatch")
    with patch("app.services.llm.orchestrator.settings") as s, patch(
        "app.services.llm.orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), gem_provider)),
    ) as resolver_mock:
        s.environment = "test"
        s.llm_provider = "mock"
        s.llm_model = "gemini-test-model"
        s.llm_max_context_messages = 10
        s.llm_temperature = 0.7
        s.llm_max_output_tokens = 1000
        s.llm_timeout_seconds = 10.0
        s.managed_gemini_runtime_enabled = True
        s.credit_ledger_enabled = True

        r_mm = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=m3,
            expected_tenant_org_id=other_org,
            credit_coordinator=coord,
            credit_rate_schedule=_active_schedule(is_active=True),
            reservation_micro_credits=50_000,
            tenant_context=tenant,
        )
    assert r_mm.status == GenerationStatus.failed
    assert r_mm.error_code == OrchestratorErrorCode.INVALID_OWNERSHIP
    assert resolver_mock.await_count == 0
    assert client.reserve_credits.await_count == 0
    assert gem_provider.generate_reply.await_count == 0
