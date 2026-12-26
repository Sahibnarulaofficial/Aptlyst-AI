"""Focused Stage F.4.6.1 offline hardening tests for streaming/SSE runtime."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest

from app.models.generation import GenerationTaskStatus
from app.models.generation_attempt import GenerationAttemptStatus
from app.services.billing.credit_conversion import CreditRateSchedule
from app.services.billing.credit_coordinator import (
    CreditCoordinator,
    InsufficientCreditsError,
)
from app.services.billing.credit_ledger.contract import (
    CreditAccountRecord,
    VerifiedTenantContext,
)
from app.services.llm.base import LLMStreamEvent, LLMUsage
from app.services.llm.entitlements import (
    InferenceEntitlementMode,
    ManagedGeminiConfig,
    OrganizationEntitlement,
)
from app.services.llm.streaming_orchestrator import (
    format_sse_event,
    stream_assistant_reply,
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


class _StreamStub:
    def __init__(self, items: list[LLMStreamEvent], *, exc: Exception | None = None, on_yield=None) -> None:
        self.provider_name = "gemini"
        self.model_name = "gemini-test-model"
        self._items = items
        self._exc = exc
        self._on_yield = on_yield
        self.closed = False
        self.calls = 0

    async def stream_reply(self, **kwargs):
        self.calls += 1
        try:
            for item in self._items:
                if self._on_yield is not None:
                    self._on_yield(item)
                yield item
            if self._exc is not None:
                raise self._exc
        finally:
            self.closed = True


def _add_visitor_msg(db, conv_id: uuid.UUID, content: str = "Hello F461"):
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


async def _collect(agen) -> list[dict]:
    return [item async for item in agen]


@pytest.mark.asyncio
async def test_f461_disconnect_before_provider_call_and_reservation_failure() -> None:
    bot, conv, bp, db, _ = _create_test_environment()
    msg = _add_visitor_msg(db, conv.id, "pre-dispatch cancel")
    tenant = VerifiedTenantContext(organization_id=bot.organization_id, source="chatbot_owner_verified")
    coord, client = _coord([_credit_account(bot.organization_id, bp.id, granted=100)])
    provider = _StreamStub([])

    # Reservation failure (insufficient credits) MUST prevent provider invocation
    with patch("app.services.llm.streaming_orchestrator.settings") as s, patch(
        "app.services.llm.streaming_orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), provider)),
    ):
        _patch_settings(s)
        out = await _collect(
            stream_assistant_reply(
                db,
                chatbot=bot,
                conversation_id=conv.id,
                visitor_message=msg,
                expected_tenant_org_id=bot.organization_id,
                credit_coordinator=coord,
                credit_rate_schedule=_active_schedule(),
                reservation_micro_credits=500_000,
                tenant_context=tenant,
            )
        )
    assert [e["event"] for e in out] == ["stream_started", "error"]
    assert provider.calls == 0
    assert client.reserve_credits.await_count == 0
    t = next(t for t in db.tasks.values() if t.visitor_message_id == msg.id)
    assert t.status == GenerationTaskStatus.failed  # NOT reconciliation_needed


@pytest.mark.asyncio
async def test_f461_disconnect_after_completed_preserves_durable_state() -> None:
    bot, conv, bp, db, _ = _create_test_environment()
    msg = _add_visitor_msg(db, conv.id, "after done")
    tenant = VerifiedTenantContext(organization_id=bot.organization_id, source="chatbot_owner_verified")
    coord, client = _coord([_credit_account(bot.organization_id, bp.id)])
    provider = _StreamStub(
        [
            LLMStreamEvent(type="text_delta", text="Done text"),
            LLMStreamEvent(
                type="done",
                model="gemini-test-model",
                usage=LLMUsage(prompt_tokens=20, completion_tokens=10, total_tokens=30),
            ),
            # Duplicate terminal usage event MUST NOT double-settle
            LLMStreamEvent(
                type="done",
                model="gemini-test-model",
                usage=LLMUsage(prompt_tokens=20, completion_tokens=10, total_tokens=30),
            ),
        ]
    )

    with patch("app.services.llm.streaming_orchestrator.settings") as s, patch(
        "app.services.llm.streaming_orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), provider)),
    ):
        _patch_settings(s)
        events = await _collect(
            stream_assistant_reply(
                db,
                chatbot=bot,
                conversation_id=conv.id,
                visitor_message=msg,
                expected_tenant_org_id=bot.organization_id,
                credit_coordinator=coord,
                credit_rate_schedule=_active_schedule(),
                reservation_micro_credits=100_000,
                tenant_context=tenant,
            )
        )

    assert [e["event"] for e in events].count("completed") == 1
    assert [e["event"] for e in events].count("error") == 0
    assert client.consume_credits.await_count == 1
    assert provider.closed is True
    t = next(t for t in db.tasks.values() if t.visitor_message_id == msg.id)
    assert t.status == GenerationTaskStatus.completed


@pytest.mark.asyncio
async def test_f461_persistence_failure_after_stream_settlement_quarantines_and_blocks_retry() -> None:
    bot, conv, bp, db, _ = _create_test_environment()
    msg = _add_visitor_msg(db, conv.id, "persist fail stream")
    tenant = VerifiedTenantContext(organization_id=bot.organization_id, source="chatbot_owner_verified")
    coord, client = _coord([_credit_account(bot.organization_id, bp.id)])
    provider = _StreamStub(
        [
            LLMStreamEvent(type="text_delta", text="Settled stream answer"),
            LLMStreamEvent(
                type="done",
                model="gemini-test-model",
                usage=LLMUsage(prompt_tokens=40, completion_tokens=20, total_tokens=60),
                request_id="req-stream-pf-1",
                latency_ms=55,
            ),
        ]
    )

    orig_commit = db.commit
    count = {"n": 0}

    async def _fail_second_commit():
        count["n"] += 1
        if count["n"] == 2:
            raise RuntimeError("Simulated DB failure on assistant message commit")
        return await orig_commit()

    db.commit = _fail_second_commit
    with patch("app.services.llm.streaming_orchestrator.settings") as s, patch(
        "app.services.llm.streaming_orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), provider)),
    ):
        _patch_settings(s)
        out = await _collect(
            stream_assistant_reply(
                db,
                chatbot=bot,
                conversation_id=conv.id,
                visitor_message=msg,
                expected_tenant_org_id=bot.organization_id,
                credit_coordinator=coord,
                credit_rate_schedule=_active_schedule(),
                reservation_micro_credits=100_000,
                tenant_context=tenant,
            )
        )
        db.commit = orig_commit
        retry = await _collect(
            stream_assistant_reply(
                db,
                chatbot=bot,
                conversation_id=conv.id,
                visitor_message=msg,
                expected_tenant_org_id=bot.organization_id,
                credit_coordinator=coord,
                credit_rate_schedule=_active_schedule(),
                reservation_micro_credits=100_000,
                tenant_context=tenant,
            )
        )

    assert out[-1]["event"] == "error"
    assert client.consume_credits.await_count == 1
    assert client.reserve_credits.await_count == 1
    assert provider.calls == 1
    t = next(t for t in db.tasks.values() if t.visitor_message_id == msg.id)
    assert t.status == GenerationTaskStatus.reconciliation_needed
    att = next(a for a in db.attempts.values() if a.generation_task_id == t.id)
    assert att.status == GenerationAttemptStatus.completed
    assert att.response_content == "Settled stream answer"
    assert att.provider_request_id == "req-stream-pf-1"
    assert att.prompt_tokens == 40
    assert att.completion_tokens == 20
    # Retry is blocked safely without calling provider again
    assert retry[-1]["event"] == "error"
    assert provider.calls == 1
    assert client.reserve_credits.await_count == 1


@pytest.mark.asyncio
async def test_f461_invalid_usage_retains_reservation_and_quarantines() -> None:
    bot, conv, bp, db, _ = _create_test_environment()
    msg = _add_visitor_msg(db, conv.id, "invalid usage")
    tenant = VerifiedTenantContext(organization_id=bot.organization_id, source="chatbot_owner_verified")
    coord, client = _coord([_credit_account(bot.organization_id, bp.id)])
    bad_usage = LLMUsage.model_construct(prompt_tokens=10, cached_prompt_tokens=50, completion_tokens=5)
    provider = _StreamStub(
        [
            LLMStreamEvent(type="text_delta", text="Bad usage text"),
            LLMStreamEvent.model_construct(type="done", model="gemini-test-model", usage=bad_usage),
        ]
    )

    with patch("app.services.llm.streaming_orchestrator.settings") as s, patch(
        "app.services.llm.streaming_orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), provider)),
    ):
        _patch_settings(s)
        out = await _collect(
            stream_assistant_reply(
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
        )

    assert out[-1]["event"] == "error"
    assert client.consume_credits.await_count == 0
    assert client.release_credits.await_count == 0
    t = next(t for t in db.tasks.values() if t.visitor_message_id == msg.id)
    assert t.status == GenerationTaskStatus.reconciliation_needed


@pytest.mark.asyncio
async def test_f461_late_terminal_event_after_lease_steal_is_fenced() -> None:
    bot, conv, bp, db, _ = _create_test_environment()
    msg = _add_visitor_msg(db, conv.id, "late done")
    tenant = VerifiedTenantContext(organization_id=bot.organization_id, source="chatbot_owner_verified")
    coord, _ = _coord([_credit_account(bot.organization_id, bp.id)])

    def _steal_on_done(item: LLMStreamEvent):
        if item.type == "done":
            for t in db.tasks.values():
                if t.visitor_message_id == msg.id:
                    t.lease_token = uuid.uuid4()

    provider = _StreamStub(
        [
            LLMStreamEvent(type="text_delta", text="Chunk"),
            LLMStreamEvent(
                type="done",
                model="gemini-test-model",
                usage=LLMUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            ),
        ],
        on_yield=_steal_on_done,
    )

    with patch("app.services.llm.streaming_orchestrator.settings") as s, patch(
        "app.services.llm.streaming_orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), provider)),
    ):
        _patch_settings(s)
        out = await _collect(
            stream_assistant_reply(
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
        )

    assert out[-1]["event"] == "error"
    assert all(m.client_message_id != f"reply:{msg.id}" for m in db.messages.values())
    t = next(t for t in db.tasks.values() if t.visitor_message_id == msg.id)
    att = next(a for a in db.attempts.values() if a.generation_task_id == t.id)
    assert att.status == GenerationAttemptStatus.stale_received


def test_f461_sse_unicode_and_newline_escaping() -> None:
    frame = format_sse_event("text_delta", {"text": "🚀 line1\r\nline2\nevent: fake"})
    assert frame.startswith("event: text_delta\ndata: ")
    assert frame.endswith("\n\n")
    assert "\nevent: fake" not in frame
    parsed = json.loads(frame.split("data: ", 1)[1].strip())
    assert parsed == {"text": "🚀 line1\r\nline2\nevent: fake"}
