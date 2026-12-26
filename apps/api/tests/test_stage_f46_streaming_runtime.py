"""Offline streaming/SSE runtime integration tests for Stage F.4.6."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest

from app.api.public_chatbots import stream_visitor_message
from app.models.generation import GenerationTaskStatus
from app.models.generation_attempt import GenerationAttemptStatus
from app.schemas.conversation import VisitorMessageCreate
from app.services.billing.credit_conversion import CreditRateSchedule
from app.services.billing.credit_coordinator import CreditCoordinator
from app.services.billing.credit_ledger.contract import (
    CreditAccountRecord,
    VerifiedTenantContext,
)
from app.services.billing.pricing import ModelPricing
from app.services.llm.base import (
    LLMProviderError,
    LLMStreamEvent,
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
from app.services.llm.streaming_orchestrator import (
    SSE_HEADERS,
    format_sse_event,
    stream_assistant_reply,
)
from tests.test_public_chat_orchestration import (
    _create_test_environment,
    _make_dummy_request,
)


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

    client.reserve_credits = AsyncMock(side_effect=_reserve)
    client.consume_credits = AsyncMock(side_effect=_consume)
    client.release_credits = AsyncMock(side_effect=_release)
    client.record_overrun = AsyncMock(return_value=MagicMock())
    return CreditCoordinator(client=client), client


class _FakeStreamProvider:
    def __init__(
        self,
        name: str,
        model: str,
        items: list[LLMStreamEvent],
        *,
        events: list[str] | None = None,
        exc_after: int | None = None,
        exc: Exception | None = None,
        on_start=None,
    ) -> None:
        self.provider_name = name
        self.model_name = model
        self._items = items
        self._events = events
        self._exc_after = exc_after
        self._exc = exc
        self._on_start = on_start
        self.closed = False
        self.calls = 0

    async def stream_reply(self, **kwargs):
        self.calls += 1
        if self._events is not None:
            self._events.append(f"provider:{self.provider_name}")
        if self._on_start is not None:
            self._on_start()
        try:
            for idx, item in enumerate(self._items):
                if self._exc is not None and self._exc_after is not None and idx == self._exc_after:
                    raise self._exc
                yield item
            if self._exc is not None and self._exc_after is None:
                raise self._exc
        finally:
            self.closed = True


def _add_visitor_msg(db, conv_id: uuid.UUID, content: str = "Hello stream"):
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


def _patch_settings(s: MagicMock, *, managed: bool = True, ledger: bool = True, provider: str = "mock") -> None:
    s.environment = "test"
    s.llm_provider = provider
    s.llm_model = "gemini-test-model"
    s.llm_max_context_messages = 10
    s.llm_temperature = 0.7
    s.llm_max_output_tokens = 1000
    s.llm_timeout_seconds = 10.0
    s.managed_gemini_runtime_enabled = managed
    s.credit_ledger_enabled = ledger


async def _collect(agen) -> list[dict]:
    return [item async for item in agen]


@pytest.mark.asyncio
async def test_f46_managed_gemini_stream_lifecycle_ordering_and_replay() -> None:
    bot, conv, bp, db, _ = _create_test_environment()
    msg = _add_visitor_msg(db, conv.id)
    tenant = VerifiedTenantContext(organization_id=bot.organization_id, source="chatbot_owner_verified")
    events_order: list[str] = []
    coord, client = _coord_with_events([_credit_account(bot.organization_id, bp.id)], events_order)

    provider = _FakeStreamProvider(
        "gemini",
        "gemini-test-model",
        [
            LLMStreamEvent(type="text_delta", text="Hello "),
            LLMStreamEvent(type="text_delta", text="world!"),
            LLMStreamEvent(
                type="done",
                model="gemini-test-model",
                usage=LLMUsage(prompt_tokens=100, completion_tokens=50, total_tokens=150),
                request_id="req-stream-1",
                latency_ms=33,
            ),
        ],
        events=events_order,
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
                reservation_micro_credits=200_000,
                tenant_context=tenant,
            )
        )
        replay = await _collect(
            stream_assistant_reply(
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
        )

    assert [e["event"] for e in out] == ["stream_started", "text_delta", "text_delta", "completed"]
    assert out[-1]["data"]["content"] == "Hello world!"
    assert out[-1]["data"]["is_idempotent_replay"] is False
    # Zero internal/billing leakage in public SSE payloads
    blob = json.dumps(out).lower()
    for forbidden in (str(bot.organization_id).lower(), "gemini", "credit", "micro", "prompt_tokens"):
        assert forbidden not in blob
    assert events_order == ["reserve", "provider:gemini", "consume", "release"]
    assert provider.closed is True

    assert [e["event"] for e in replay] == ["stream_started", "completed"]
    assert replay[-1]["data"]["is_idempotent_replay"] is True
    assert provider.calls == 1
    assert client.reserve_credits.await_count == 1


@pytest.mark.asyncio
async def test_f46_trial_groq_and_byok_stream_without_credit_debits() -> None:
    # Free-trial Groq
    bot, conv, bp, db, _ = _create_test_environment()
    msg1 = _add_visitor_msg(db, conv.id, "Trial")
    ev1: list[str] = []
    coord1, client1 = _coord_with_events([_credit_account(bot.organization_id, bp.id)], ev1)
    groq = _FakeStreamProvider(
        "groq",
        "openai/gpt-oss-120b",
        [
            LLMStreamEvent(type="text_delta", text="Trial stream"),
            LLMStreamEvent(
                type="done",
                model="openai/gpt-oss-120b",
                usage=LLMUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            ),
        ],
        events=ev1,
    )
    trial_ent = OrganizationEntitlement(
        mode=InferenceEntitlementMode.TRIAL_GROQ,
        organization_id=bot.organization_id,
        permitted_providers=TRIAL_ALLOWED_PROVIDERS,
        is_trial=True,
    )
    with patch("app.services.llm.streaming_orchestrator.settings") as s, patch(
        "app.services.llm.streaming_orchestrator.resolve_organization_llm_entitlement",
        new=AsyncMock(return_value=trial_ent),
    ):
        _patch_settings(s, managed=False, ledger=False, provider="groq")
        out_trial = await _collect(
            stream_assistant_reply(
                db,
                chatbot=bot,
                conversation_id=conv.id,
                visitor_message=msg1,
                provider=groq,
                expected_tenant_org_id=bot.organization_id,
                credit_coordinator=coord1,
            )
        )
    assert [e["event"] for e in out_trial] == ["stream_started", "text_delta", "completed"]
    assert client1.reserve_credits.await_count == 0
    assert groq.closed is True

    # Paid BYOK
    msg2 = _add_visitor_msg(db, conv.id, "BYOK")
    openai_p = _FakeStreamProvider(
        "openai",
        "gpt-4o-mini",
        [
            LLMStreamEvent(type="text_delta", text="BYOK stream"),
            LLMStreamEvent(
                type="done",
                model="gpt-4o-mini",
                usage=LLMUsage(prompt_tokens=12, completion_tokens=6, total_tokens=18),
            ),
        ],
    )
    byok_ent = OrganizationEntitlement(
        mode=InferenceEntitlementMode.PAID_BYOK,
        organization_id=bot.organization_id,
        permitted_providers=frozenset({"openai"}),
        is_paid=True,
        byok_config=BYOKProviderConfig(provider_name="openai", model_name="gpt-4o-mini", has_valid_key=True),
    )
    byok_pricing = ModelPricing(
        model_name="gpt-4o-mini",
        pricing_version="byok-test-v1",
        input_rate_micros_per_million=150_000,
        output_rate_micros_per_million=600_000,
        max_input_tokens=16384,
        max_output_tokens=1000,
    )
    with patch("app.services.llm.streaming_orchestrator.settings") as s, patch(
        "app.services.llm.streaming_orchestrator.resolve_organization_llm_entitlement",
        new=AsyncMock(return_value=byok_ent),
    ):
        _patch_settings(s, managed=False, ledger=False, provider="mock")
        out_byok = await _collect(
            stream_assistant_reply(
                db,
                chatbot=bot,
                conversation_id=conv.id,
                visitor_message=msg2,
                provider=openai_p,
                pricing=byok_pricing,
                expected_tenant_org_id=bot.organization_id,
                credit_coordinator=coord1,
            )
        )
    assert [e["event"] for e in out_byok] == ["stream_started", "text_delta", "completed"]
    assert client1.reserve_credits.await_count == 0
    assert openai_p.closed is True


@pytest.mark.asyncio
async def test_f46_definite_error_partial_error_missing_usage_cancel_and_fence() -> None:
    bot, conv, bp, db, _ = _create_test_environment()
    tenant = VerifiedTenantContext(organization_id=bot.organization_id, source="chatbot_owner_verified")

    # 1. Definite rejection with ZERO deltas -> release reservation
    m1 = _add_visitor_msg(db, conv.id, "def")
    ev1: list[str] = []
    c1, cl1 = _coord_with_events([_credit_account(bot.organization_id, bp.id)], ev1)
    p1 = _FakeStreamProvider(
        "gemini",
        "gemini-test-model",
        [],
        events=ev1,
        exc=LLMProviderError("bad req", status_code=400, is_definite_rejection=True),
    )
    with patch("app.services.llm.streaming_orchestrator.settings") as s, patch(
        "app.services.llm.streaming_orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), p1)),
    ):
        _patch_settings(s)
        o1 = await _collect(
            stream_assistant_reply(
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
        )
    assert o1[-1]["event"] == "error"
    assert ev1 == ["reserve", "provider:gemini", "release"]
    assert cl1.release_credits.await_count == 1

    # 2. Error AFTER partial delta -> DO NOT release reservation
    m2 = _add_visitor_msg(db, conv.id, "partial")
    ev2: list[str] = []
    c2, cl2 = _coord_with_events([_credit_account(bot.organization_id, bp.id)], ev2)
    p2 = _FakeStreamProvider(
        "gemini",
        "gemini-test-model",
        [LLMStreamEvent(type="text_delta", text="Partial ")],
        events=ev2,
        exc=LLMProviderError("late fail", status_code=400, is_definite_rejection=True),
    )
    with patch("app.services.llm.streaming_orchestrator.settings") as s, patch(
        "app.services.llm.streaming_orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), p2)),
    ):
        _patch_settings(s)
        o2 = await _collect(
            stream_assistant_reply(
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
        )
    assert o2[-1]["event"] == "error"
    assert cl2.release_credits.await_count == 0
    assert cl2.consume_credits.await_count == 0

    # 3. Missing terminal usage -> retain reservation & quarantine task
    m3 = _add_visitor_msg(db, conv.id, "nousage")
    c3, cl3 = _coord_with_events([_credit_account(bot.organization_id, bp.id)], [])
    p3 = _FakeStreamProvider(
        "gemini",
        "gemini-test-model",
        [LLMStreamEvent(type="text_delta", text="No usage "), LLMStreamEvent(type="done", usage=None)],
    )
    with patch("app.services.llm.streaming_orchestrator.settings") as s, patch(
        "app.services.llm.streaming_orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), p3)),
    ):
        _patch_settings(s)
        o3 = await _collect(
            stream_assistant_reply(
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
        )
    assert o3[-1]["event"] == "error"
    assert cl3.release_credits.await_count == 0
    assert cl3.consume_credits.await_count == 0
    t3 = next(t for t in db.tasks.values() if t.visitor_message_id == m3.id)
    assert t3.status == GenerationTaskStatus.reconciliation_needed

    # 4. CancelledError during stream -> closes stream, retains reservation, re-raises
    m4 = _add_visitor_msg(db, conv.id, "cancel")
    c4, cl4 = _coord_with_events([_credit_account(bot.organization_id, bp.id)], [])
    p4 = _FakeStreamProvider(
        "gemini",
        "gemini-test-model",
        [LLMStreamEvent(type="text_delta", text="Before cancel")],
        exc=asyncio.CancelledError(),
    )
    with patch("app.services.llm.streaming_orchestrator.settings") as s, patch(
        "app.services.llm.streaming_orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), p4)),
    ):
        _patch_settings(s)
        with pytest.raises(asyncio.CancelledError):
            await _collect(
                stream_assistant_reply(
                    db,
                    chatbot=bot,
                    conversation_id=conv.id,
                    visitor_message=m4,
                    expected_tenant_org_id=bot.organization_id,
                    credit_coordinator=c4,
                    credit_rate_schedule=_active_schedule(),
                    reservation_micro_credits=50_000,
                    tenant_context=tenant,
                )
            )
    assert p4.closed is True
    assert cl4.release_credits.await_count == 0
    t4 = next(t for t in db.tasks.values() if t.visitor_message_id == m4.id)
    assert t4.status == GenerationTaskStatus.reconciliation_needed

    # 5. Stale worker fencing during stream -> no assistant message persisted
    m5 = _add_visitor_msg(db, conv.id, "stale")
    c5, _ = _coord_with_events([_credit_account(bot.organization_id, bp.id)], [])

    def _steal_lease():
        for t in db.tasks.values():
            if t.visitor_message_id == m5.id:
                t.lease_token = uuid.uuid4()

    p5 = _FakeStreamProvider(
        "gemini",
        "gemini-test-model",
        [
            LLMStreamEvent(type="text_delta", text="Stale"),
            LLMStreamEvent(
                type="done",
                model="gemini-test-model",
                usage=LLMUsage(prompt_tokens=5, completion_tokens=5, total_tokens=10),
            ),
        ],
        on_start=_steal_lease,
    )
    with patch("app.services.llm.streaming_orchestrator.settings") as s, patch(
        "app.services.llm.streaming_orchestrator.resolve_chatbot_authorized_provider",
        new=AsyncMock(return_value=(_managed_ent(bot.organization_id), p5)),
    ):
        _patch_settings(s)
        o5 = await _collect(
            stream_assistant_reply(
                db,
                chatbot=bot,
                conversation_id=conv.id,
                visitor_message=m5,
                expected_tenant_org_id=bot.organization_id,
                credit_coordinator=c5,
                credit_rate_schedule=_active_schedule(),
                reservation_micro_credits=50_000,
                tenant_context=tenant,
            )
        )
    assert o5[-1]["event"] == "error"
    assert all(m.client_message_id != f"reply:{m5.id}" for m in db.messages.values())


@pytest.mark.asyncio
async def test_f46_sse_framing_headers_and_endpoint_contract() -> None:
    frame = format_sse_event("text_delta", {"text": "line1\nline2"})
    assert frame.startswith("event: text_delta\ndata: ")
    assert frame.endswith("\n\n")
    assert "\nline2" not in frame  # JSON-escaped newline preserves SSE framing
    assert json.loads(frame.split("data: ", 1)[1].strip()) == {"text": "line1\nline2"}

    bot, conv, _, db, v_session = _create_test_environment()
    req = _make_dummy_request()
    body = VisitorMessageCreate(content="Hello SSE endpoint")

    async def _fake_stream(**kwargs):
        yield {"event": "stream_started", "data": {"conversation_id": str(conv.id), "visitor_message_id": "x", "task_id": "t"}}
        yield {"event": "text_delta", "data": {"text": "Hi!"}}
        yield {"event": "completed", "data": {"assistant_message_id": "a", "content": "Hi!", "generation_status": "completed", "is_idempotent_replay": False}}

    with patch("app.api.public_chatbots.settings") as ps, patch(
        "app.api.public_chatbots.stream_assistant_reply",
        side_effect=_fake_stream,
    ):
        ps.environment = "test"
        ps.llm_provider = "mock"
        ps.session_accounting_enabled = False
        ps.managed_gemini_runtime_enabled = False
        ps.rate_limit_message_create_per_visitor_minute = 100
        ps.rate_limit_message_create_per_ip_minute = 100

        resp = await stream_visitor_message(
            bot_id=bot.id,
            conversation_id=conv.id,
            body=body,
            request=req,
            db=db,
            session=v_session,
        )
        raw_chunks = [chunk async for chunk in resp.body_iterator]

    assert resp.media_type == "text/event-stream"
    for k, v in SSE_HEADERS.items():
        assert resp.headers.get(k) == v
    joined = "".join(c.decode("utf-8") if isinstance(c, bytes) else c for c in raw_chunks)
    assert "event: stream_started" in joined
    assert "event: text_delta" in joined
    assert "event: completed" in joined
