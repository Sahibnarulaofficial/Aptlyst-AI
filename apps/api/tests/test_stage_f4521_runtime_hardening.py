"""Offline hardening tests for Stage F.4.5.2.1 non-streaming runtime."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest

from app.models.generation import GenerationTaskStatus
from app.models.generation_attempt import GenerationAttemptStatus
from app.schemas.conversation import GenerationStatus
from app.services.billing.credit_conversion import CreditRateSchedule
from app.services.billing.credit_coordinator import (
    CreditCoordinator,
    build_credit_idempotency_key,
)
from app.services.billing.credit_ledger.contract import (
    CreditAccountRecord,
    VerifiedTenantContext,
)
from app.services.llm.base import LLMResponse, LLMUsage
from app.services.llm.entitlements import (
    InferenceEntitlementMode,
    ManagedGeminiConfig,
    OrganizationEntitlement,
)
from app.services.llm.orchestrator import (
    OrchestratorErrorCode,
    orchestrate_assistant_reply,
)
from tests.test_public_chat_orchestration import _create_test_environment


def _active_schedule() -> CreditRateSchedule:
    return CreditRateSchedule(
        model_name="gemini-test-model",
        pricing_version="test-pricing-v1",
        conversion_version="test-conv-v1",
        input_rate_micros_per_million=1_500_000,
        cached_input_rate_micros_per_million=75_000,
        output_rate_micros_per_million=7_500_000,
        thinking_billed_as_output=True,
        is_active=True,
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


def _coord(accounts: list[CreditAccountRecord]) -> tuple[CreditCoordinator, MagicMock]:
    client = MagicMock()
    client.list_credit_accounts = AsyncMock(return_value=accounts)
    client.reserve_credits = AsyncMock(return_value=MagicMock())
    client.consume_credits = AsyncMock(return_value=MagicMock())
    client.release_credits = AsyncMock(return_value=MagicMock())
    client.record_overrun = AsyncMock(return_value=MagicMock())
    return CreditCoordinator(client=client), client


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


def _patch_settings(s: MagicMock) -> None:
    s.environment = "test"
    s.llm_provider = "mock"
    s.llm_model = "gemini-test-model"
    s.llm_max_context_messages = 10
    s.llm_temperature = 0.7
    s.llm_max_output_tokens = 1000
    s.llm_timeout_seconds = 10.0
    s.managed_gemini_runtime_enabled = True
    s.credit_ledger_enabled = True


@pytest.mark.asyncio
async def test_f4521_persistence_failure_after_managed_success_quarantines_and_blocks_retry() -> None:
    bot, conv, bp, db, _ = _create_test_environment()
    msg = _add_visitor_msg(db, conv.id, "persist fail")
    tenant = VerifiedTenantContext(organization_id=bot.organization_id, source="chatbot_owner_verified")
    coord, client = _coord([_credit_account(bot.organization_id, bp.id)])

    gem_resp = LLMResponse(
        content="Billable answer",
        model="gemini-test-model",
        usage=LLMUsage(prompt_tokens=100, completion_tokens=50, total_tokens=150),
        request_id="req-gem-persist-1",
        latency_ms=42,
    )
    gem_provider = MagicMock()
    gem_provider.provider_name = "gemini"
    gem_provider.model_name = "gemini-test-model"
    gem_provider.generate_reply = AsyncMock(return_value=gem_resp)

    # Fail ONLY the second commit (assistant reply persistence after Phase 5 commit).
    original_commit = db.commit
    commit_calls = {"count": 0}

    async def _fail_second_commit():
        commit_calls["count"] += 1
        if commit_calls["count"] == 2:
            raise RuntimeError("Simulated DB commit failure persisting assistant message")
        return await original_commit()

    db.commit = _fail_second_commit

    with patch("app.services.llm.orchestrator.settings") as s, patch(
        "app.services.llm.orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), gem_provider)),
    ):
        _patch_settings(s)
        res = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=msg,
            expected_tenant_org_id=bot.organization_id,
            credit_coordinator=coord,
            credit_rate_schedule=_active_schedule(),
            reservation_micro_credits=200_000,
            tenant_context=tenant,
        )

        # Retry MUST be blocked as TASK_QUARANTINED without re-invoking provider or ledger
        db.commit = original_commit
        retry = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=msg,
            expected_tenant_org_id=bot.organization_id,
            credit_coordinator=coord,
            credit_rate_schedule=_active_schedule(),
            reservation_micro_credits=200_000,
            tenant_context=tenant,
        )

    assert res.status == GenerationStatus.failed
    assert res.error_code == OrchestratorErrorCode.SETTLEMENT_FAILED
    assert res.task is not None and res.task.status == GenerationTaskStatus.reconciliation_needed
    assert res.attempt is not None
    assert res.attempt.status == GenerationAttemptStatus.completed
    assert res.attempt.provider == "gemini"
    assert res.attempt.response_content == "Billable answer"
    assert res.attempt.provider_request_id == "req-gem-persist-1"
    assert res.attempt.prompt_tokens == 100
    assert res.attempt.completion_tokens == 50
    assert res.attempt.latency_ms == 42
    # Reservation was settled (consume=1, partial release of unused=1), NOT refunded on commit error
    assert client.consume_credits.await_count == 1
    assert client.reserve_credits.await_count == 1
    assert gem_provider.generate_reply.await_count == 1

    # Retry blocked safely
    assert retry.status == GenerationStatus.failed
    assert retry.error_code == OrchestratorErrorCode.TASK_QUARANTINED
    assert gem_provider.generate_reply.await_count == 1
    assert client.reserve_credits.await_count == 1


@pytest.mark.asyncio
async def test_f4521_missing_usage_preserves_attempt_response_metadata() -> None:
    bot, conv, bp, db, _ = _create_test_environment()
    msg = _add_visitor_msg(db, conv.id, "missing usage meta")
    tenant = VerifiedTenantContext(organization_id=bot.organization_id, source="chatbot_owner_verified")
    coord, client = _coord([_credit_account(bot.organization_id, bp.id)])

    gem_resp = LLMResponse.model_construct(
        content="Answer without usage",
        model="gemini-test-model",
        usage=None,
        request_id="req-gem-no-usage",
        latency_ms=88,
    )
    gem_provider = MagicMock()
    gem_provider.provider_name = "gemini"
    gem_provider.model_name = "gemini-test-model"
    gem_provider.generate_reply = AsyncMock(return_value=gem_resp)

    with patch("app.services.llm.orchestrator.settings") as s, patch(
        "app.services.llm.orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), gem_provider)),
    ):
        _patch_settings(s)
        res = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=msg,
            expected_tenant_org_id=bot.organization_id,
            credit_coordinator=coord,
            credit_rate_schedule=_active_schedule(),
            reservation_micro_credits=50_000,
            tenant_context=tenant,
        )

    assert res.status == GenerationStatus.failed
    assert res.error_code == OrchestratorErrorCode.SETTLEMENT_FAILED
    assert res.task is not None and res.task.status == GenerationTaskStatus.reconciliation_needed
    assert res.attempt is not None
    assert res.attempt.status == GenerationAttemptStatus.completed
    assert res.attempt.provider == "gemini"
    assert res.attempt.response_content == "Answer without usage"
    assert res.attempt.provider_request_id == "req-gem-no-usage"
    assert res.attempt.latency_ms == 88
    assert client.consume_credits.await_count == 0
    assert client.release_credits.await_count == 0


@pytest.mark.asyncio
async def test_f4521_stale_worker_fenced_after_managed_gemini_io() -> None:
    bot, conv, bp, db, _ = _create_test_environment()
    msg = _add_visitor_msg(db, conv.id, "stale lease")
    tenant = VerifiedTenantContext(organization_id=bot.organization_id, source="chatbot_owner_verified")
    coord, client = _coord([_credit_account(bot.organization_id, bp.id)])

    gem_resp = LLMResponse(
        content="Stale reply",
        model="gemini-test-model",
        usage=LLMUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )

    async def _mutate_lease_during_io(**kwargs):
        # Simulate another worker taking over the lease while provider I/O was in flight.
        for t in db.tasks.values():
            if t.visitor_message_id == msg.id:
                t.lease_token = uuid.uuid4()
        return gem_resp

    gem_provider = MagicMock()
    gem_provider.provider_name = "gemini"
    gem_provider.model_name = "gemini-test-model"
    gem_provider.generate_reply = AsyncMock(side_effect=_mutate_lease_during_io)

    with patch("app.services.llm.orchestrator.settings") as s, patch(
        "app.services.llm.orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), gem_provider)),
    ):
        _patch_settings(s)
        res = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=msg,
            expected_tenant_org_id=bot.organization_id,
            credit_coordinator=coord,
            credit_rate_schedule=_active_schedule(),
            reservation_micro_credits=50_000,
            tenant_context=tenant,
        )

    assert res.status == GenerationStatus.failed
    assert res.error_code == OrchestratorErrorCode.STALE_LEASE_FENCED
    assert res.reply_message is None
    assert res.attempt is not None and res.attempt.status == GenerationAttemptStatus.stale_received
    # Assistant message must NOT be persisted by stale worker
    assert all(m.client_message_id != f"reply:{msg.id}" for m in db.messages.values())


def test_f4521_idempotency_key_determinism_and_db_enum_compatibility() -> None:
    task_id = uuid.uuid4()
    k1 = build_credit_idempotency_key(action="reserve", generation_task_id=task_id, attempt_number=1, pool_type="included")
    k2 = build_credit_idempotency_key(action="reserve", generation_task_id=task_id, attempt_number=1, pool_type="included")
    assert k1 == k2
    assert len(k1) <= 128

    assert {s.value for s in GenerationTaskStatus} == {
        "pending",
        "completed",
        "failed",
        "skipped",
        "reconciliation_needed",
    }
    assert {s.value for s in GenerationAttemptStatus} == {
        "claimed",
        "dispatched",
        "completed",
        "failed",
        "ambiguous",
        "stale_received",
    }
