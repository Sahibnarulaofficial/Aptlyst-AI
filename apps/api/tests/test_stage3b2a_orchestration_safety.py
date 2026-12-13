"""Stage 3B.2a regression tests: provider attribution, settlement metadata,
cancellation quarantine, transport error sanitization, and pre-dispatch sanitization.
"""

import asyncio
import logging
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import Response
from pydantic import ValidationError

from app.api.public_chatbots import create_visitor_message
from app.models.billing import ReservationStatus
from app.models.generation import GenerationTaskStatus
from app.models.generation_attempt import GenerationAttemptStatus
from app.schemas.conversation import GenerationStatus, VisitorMessageCreate
from app.services.billing.accounting import SettlementResult, settle_reservation
from app.services.billing.pricing import GROQ_GPT_OSS_120B_PRICING, MOCK_GPT_4O_MINI_PRICING
from app.services.llm.base import (
    BaseLLMProvider,
    LLMMessage,
    LLMProviderError,
    LLMResponse,
    LLMUsage,
)
from app.services.llm.groq import GroqProvider
from app.services.llm.mock import MockLLMProvider
from app.services.llm.orchestrator import (
    OrchestratorErrorCode,
    orchestrate_assistant_reply,
)
from tests.test_public_chat_orchestration import (
    _create_test_environment,
    _make_dummy_request,
)


# ===========================================================================
# 1. Provider Identity & Attribution
# ===========================================================================


def test_provider_name_contracts_on_base_mock_and_groq() -> None:
    """BaseLLMProvider, MockLLMProvider, and GroqProvider expose explicit provider_name."""
    assert BaseLLMProvider.provider_name == "unknown"
    assert MockLLMProvider.provider_name == "mock"
    assert GroqProvider.provider_name == "groq"

    mock_p = MockLLMProvider()
    groq_p = GroqProvider(api_key="gsk_test_key_12345", model_name="openai/gpt-oss-120b")
    assert mock_p.provider_name == "mock"
    assert groq_p.provider_name == "groq"


@pytest.mark.asyncio
async def test_groq_provider_records_groq_attribution_not_openai_gpt() -> None:
    """Groq + openai/gpt-oss-120b must record provider='groq' on attempt and LLMUsageLog."""
    bot, conv, bp, db, v_session = _create_test_environment()
    req = _make_dummy_request()
    resp = Response()
    body = VisitorMessageCreate(content="Hello Groq")

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        payload = {
            "id": "chatcmpl-groq-attr-1",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "Groq reply"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
        }
        return httpx.Response(200, content=json.dumps(payload).encode())

    groq_provider = GroqProvider(
        api_key="gsk_test_key_12345",
        model_name="openai/gpt-oss-120b",
        transport=httpx.MockTransport(handler),
    )

    from app.services.llm.entitlements import (
        InferenceEntitlementMode,
        OrganizationEntitlement,
        TRIAL_ALLOWED_PROVIDERS,
    )

    trial_ent = OrganizationEntitlement(
        mode=InferenceEntitlementMode.TRIAL_GROQ,
        organization_id=bot.organization_id,
        permitted_providers=TRIAL_ALLOWED_PROVIDERS,
        is_trial=True,
    )

    with patch("app.api.public_chatbots.settings") as pub_settings, patch(
        "app.services.llm.orchestrator.settings"
    ) as orch_settings, patch(
        "app.services.llm.orchestrator.resolve_organization_llm_entitlement",
        new=AsyncMock(return_value=trial_ent),
    ), patch(
        "app.services.llm.orchestrator.resolve_provider_for_entitlement",
        return_value=groq_provider,
    ):
        pub_settings.llm_provider = "groq"
        pub_settings.rate_limit_message_create_per_visitor_minute = 100
        pub_settings.rate_limit_message_create_per_ip_minute = 100
        orch_settings.llm_provider = "groq"
        orch_settings.llm_model = "openai/gpt-oss-120b"
        orch_settings.llm_max_context_messages = 10
        orch_settings.llm_temperature = 0.7
        orch_settings.llm_max_output_tokens = 1000
        orch_settings.llm_timeout_seconds = 10.0

        res = await create_visitor_message(
            bot_id=bot.id,
            conversation_id=conv.id,
            body=body,
            request=req,
            response=resp,
            db=db,
            session=v_session,
        )

    assert res.generation_status == GenerationStatus.completed
    attempts = list(db.attempts.values())
    assert len(attempts) == 1
    assert attempts[0].provider == "groq"
    assert attempts[0].model == "openai/gpt-oss-120b"
    assert attempts[0].provider != "openai/gpt"

    logs = list(db.usage_logs.values())
    assert len(logs) == 1
    assert logs[0].provider == "groq"
    assert logs[0].model == "openai/gpt-oss-120b"
    assert logs[0].pricing_version == "groq-2026-11"
    assert logs[0].provider != "openai/gpt"


@pytest.mark.asyncio
async def test_mock_provider_records_mock_attribution() -> None:
    """Mock provider must record provider='mock' on both attempt and usage log."""
    bot, conv, bp, db, v_session = _create_test_environment()
    req = _make_dummy_request()
    resp = Response()
    body = VisitorMessageCreate(content="Hello Mock")
    mock_provider = MockLLMProvider()

    with patch("app.api.public_chatbots.settings") as pub_settings, patch(
        "app.services.llm.orchestrator.settings"
    ) as orch_settings, patch(
        "app.services.llm.orchestrator.get_llm_provider",
        return_value=mock_provider,
    ):
        pub_settings.llm_provider = "mock"
        pub_settings.rate_limit_message_create_per_visitor_minute = 100
        pub_settings.rate_limit_message_create_per_ip_minute = 100
        orch_settings.llm_provider = "mock"
        orch_settings.llm_model = "mock-gpt-4o-mini"
        orch_settings.llm_max_context_messages = 10
        orch_settings.llm_temperature = 0.7
        orch_settings.llm_max_output_tokens = 1000
        orch_settings.llm_timeout_seconds = 10.0

        res = await create_visitor_message(
            bot_id=bot.id,
            conversation_id=conv.id,
            body=body,
            request=req,
            response=resp,
            db=db,
            session=v_session,
        )

    assert res.generation_status == GenerationStatus.completed
    attempts = list(db.attempts.values())
    logs = list(db.usage_logs.values())
    assert attempts[0].provider == "mock"
    assert logs[0].provider == "mock"


@pytest.mark.asyncio
async def test_settle_reservation_without_explicit_provider_never_splits_model_name() -> None:
    """settle_reservation must not derive provider from model_name.split('-')[0]."""
    bot, conv, bp, db, _ = _create_test_environment()
    from app.models.billing import UsageReservation
    from app.models.generation import GenerationTask

    task_id = uuid.uuid4()
    task = GenerationTask(
        id=task_id,
        conversation_id=conv.id,
        visitor_message_id=uuid.uuid4(),
        organization_id=bot.organization_id,
        billing_period_id=bp.id,
        status=GenerationTaskStatus.pending,
        lease_token=uuid.uuid4(),
    )
    db.tasks[task_id] = task

    res_id = uuid.uuid4()
    reservation = UsageReservation(
        id=res_id,
        generation_task_id=task_id,
        organization_id=bot.organization_id,
        billing_period_id=bp.id,
        lease_token=task.lease_token,
        tokens_reserved=5000,
        cost_micros_reserved=5000,
        status=ReservationStatus.active,
    )
    db.reservations[res_id] = reservation
    bp.tokens_reserved = 5000
    bp.cost_micros_reserved = 5000

    res = await settle_reservation(
        db,
        reservation_id=res_id,
        organization_id=bot.organization_id,
        actual_tokens=100,
        actual_cost_micros=50,
        prompt_tokens=80,
        completion_tokens=20,
        pricing=GROQ_GPT_OSS_120B_PRICING,
        provider=None,
    )
    assert res.success is True
    assert res.usage_log is not None
    assert res.usage_log.provider != "openai/gpt"
    assert res.usage_log.provider == "unknown"


# ===========================================================================
# 2. Settlement Metadata Propagation
# ===========================================================================


@pytest.mark.asyncio
async def test_settlement_metadata_propagates_latency_and_request_id_on_success() -> None:
    """Success path must persist latency_ms, request_id, model, pricing_version, and tokens."""
    bot, conv, bp, db, v_session = _create_test_environment()
    req = _make_dummy_request()
    resp = Response()
    body = VisitorMessageCreate(content="Check latency metadata")

    class MetaProvider(BaseLLMProvider):
        provider_name = "groq"

        async def generate_reply(self, *args, **kwargs) -> LLMResponse:
            return LLMResponse(
                content="Metadata reply",
                model="openai/gpt-oss-120b",
                usage=LLMUsage(prompt_tokens=25, completion_tokens=15, total_tokens=40),
                finish_reason="stop",
                latency_ms=342,
                request_id="req_groq_98765",
            )

    from app.services.llm.entitlements import (
        InferenceEntitlementMode,
        OrganizationEntitlement,
        TRIAL_ALLOWED_PROVIDERS,
    )

    trial_ent = OrganizationEntitlement(
        mode=InferenceEntitlementMode.TRIAL_GROQ,
        organization_id=bot.organization_id,
        permitted_providers=TRIAL_ALLOWED_PROVIDERS,
        is_trial=True,
    )

    with patch("app.api.public_chatbots.settings") as pub_settings, patch(
        "app.services.llm.orchestrator.settings"
    ) as orch_settings, patch(
        "app.services.llm.orchestrator.resolve_organization_llm_entitlement",
        new=AsyncMock(return_value=trial_ent),
    ), patch(
        "app.services.llm.orchestrator.resolve_provider_for_entitlement",
        return_value=MetaProvider(),
    ):
        pub_settings.llm_provider = "groq"
        pub_settings.rate_limit_message_create_per_visitor_minute = 100
        pub_settings.rate_limit_message_create_per_ip_minute = 100
        orch_settings.llm_provider = "groq"
        orch_settings.llm_model = "openai/gpt-oss-120b"
        orch_settings.llm_max_context_messages = 10
        orch_settings.llm_temperature = 0.7
        orch_settings.llm_max_output_tokens = 1000
        orch_settings.llm_timeout_seconds = 10.0

        res = await create_visitor_message(
            bot_id=bot.id,
            conversation_id=conv.id,
            body=body,
            request=req,
            response=resp,
            db=db,
            session=v_session,
        )

    assert res.generation_status == GenerationStatus.completed
    att = list(db.attempts.values())[0]
    log = list(db.usage_logs.values())[0]

    assert att.latency_ms == 342
    assert att.provider_request_id == "req_groq_98765"
    assert att.prompt_tokens == 25
    assert att.completion_tokens == 15

    assert log.provider == "groq"
    assert log.model == "openai/gpt-oss-120b"
    assert log.pricing_version == "groq-2026-11"
    assert log.prompt_tokens == 25
    assert log.completion_tokens == 15
    assert log.total_tokens == 40
    assert log.latency_ms == 342


@pytest.mark.asyncio
async def test_settlement_failure_preserves_attempt_latency_and_request_id() -> None:
    """When settle_reservation fails, attempt must still preserve latency_ms and provider_request_id."""
    bot, conv, bp, db, _ = _create_test_environment()
    from app.models.conversation import Message, MessageSenderType

    visitor_msg = Message(
        id=uuid.uuid4(),
        conversation_id=conv.id,
        sender_type=MessageSenderType.visitor,
        content="Trigger settlement failure",
    )
    db.messages[visitor_msg.id] = visitor_msg

    class MetaProvider(BaseLLMProvider):
        provider_name = "groq"

        async def generate_reply(self, *args, **kwargs) -> LLMResponse:
            return LLMResponse(
                content="Reply before settlement failure",
                model="openai/gpt-oss-120b",
                usage=LLMUsage(prompt_tokens=30, completion_tokens=10, total_tokens=40),
                finish_reason="stop",
                latency_ms=415,
                request_id="req_groq_settle_fail",
            )

    with patch("app.services.llm.orchestrator.settings") as orch_settings, patch(
        "app.services.llm.orchestrator.settle_reservation",
        new=AsyncMock(return_value=SettlementResult(success=False, message="Simulated settlement rejection")),
    ):
        orch_settings.llm_provider = "groq"
        orch_settings.llm_model = "openai/gpt-oss-120b"
        orch_settings.llm_max_context_messages = 10
        orch_settings.llm_temperature = 0.7
        orch_settings.llm_max_output_tokens = 1000
        orch_settings.llm_timeout_seconds = 10.0

        res = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=visitor_msg,
            pricing=GROQ_GPT_OSS_120B_PRICING,
            provider=MetaProvider(),
        )

    assert res.status == GenerationStatus.failed
    assert res.error_code == OrchestratorErrorCode.SETTLEMENT_FAILED
    assert res.task is not None
    assert res.task.status == GenerationTaskStatus.reconciliation_needed
    assert res.attempt is not None
    assert res.attempt.provider == "groq"
    assert res.attempt.latency_ms == 415
    assert res.attempt.provider_request_id == "req_groq_settle_fail"
    assert res.attempt.completed_at is not None


# ===========================================================================
# 3. Transport Error Classification & Sanitization
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda req: httpx.RemoteProtocolError("secret_url=https://api.groq.com/internal?key=gsk_leak", request=req),
        lambda req: httpx.ReadError("read failed with Authorization: Bearer gsk_leak", request=req),
        lambda req: httpx.WriteError("write failed body={\"prompt\":\"secret\"}", request=req),
        lambda req: httpx.CloseError("close failed", request=req),
        lambda req: httpx.DecodingError("decode failed raw_body=secret", request=req),
    ],
)
async def test_groq_transport_http_errors_wrapped_sanitized_and_ambiguous(exc_factory) -> None:
    """All non-connect httpx.HTTPError subclasses must become sanitized ambiguous LLMProviderError."""
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc_factory(request)

    provider = GroqProvider(
        api_key="gsk_leak",
        model_name="openai/gpt-oss-120b",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply([LLMMessage(role="user", content="hello")])

    err = exc_info.value
    assert err.is_definite_rejection is False
    msg = str(err)
    assert "Groq transport error" in msg
    assert "gsk_leak" not in msg
    assert "https://" not in msg
    assert "Authorization" not in msg
    assert "raw_body" not in msg


# ===========================================================================
# 4. Pre-Dispatch Error Sanitization
# ===========================================================================


@pytest.mark.asyncio
async def test_pre_dispatch_validation_error_never_leaks_visitor_prompt(caplog) -> None:
    """Pydantic ValidationError in Phase 4 must not leak sentinel visitor text to logs, DB, or response."""
    bot, conv, bp, db, v_session = _create_test_environment()
    req = _make_dummy_request()
    resp = Response()
    sentinel = "SENTINEL_SECRET_VISITOR_TEXT_998877"
    body = VisitorMessageCreate(content=sentinel)

    # Trigger a real Pydantic ValidationError containing input_value=sentinel
    try:
        LLMMessage(role="invalid_role", content=sentinel)  # type: ignore[arg-type]
    except ValidationError as real_val_err:
        raised_err = real_val_err

    with patch("app.api.public_chatbots.settings") as pub_settings, patch(
        "app.services.llm.orchestrator.settings"
    ) as orch_settings, patch(
        "app.services.llm.orchestrator.build_conversation_context",
        new=AsyncMock(side_effect=raised_err),
    ), caplog.at_level(logging.ERROR, logger="app.services.llm.orchestrator"):
        pub_settings.llm_provider = "mock"
        pub_settings.rate_limit_message_create_per_visitor_minute = 100
        pub_settings.rate_limit_message_create_per_ip_minute = 100
        orch_settings.llm_provider = "mock"
        orch_settings.llm_model = "mock-gpt-4o-mini"
        orch_settings.llm_max_context_messages = 10

        res = await create_visitor_message(
            bot_id=bot.id,
            conversation_id=conv.id,
            body=body,
            request=req,
            response=resp,
            db=db,
            session=v_session,
        )

    assert res.generation_status == GenerationStatus.failed
    assert sentinel not in (res.generation_error or "")
    assert sentinel not in caplog.text

    att = list(db.attempts.values())[0]
    task = list(db.tasks.values())[0]
    assert att.error_type == "ValidationError"
    assert sentinel not in (att.error_message or "")
    assert sentinel not in (task.last_error or "")


# ===========================================================================
# 5. Cancellation Safety (Phase 6 & Transaction 2)
# ===========================================================================


@pytest.mark.asyncio
async def test_cancellation_during_phase6_provider_io_quarantines_and_reraises() -> None:
    """asyncio.CancelledError while awaiting generate_reply must quarantine task/attempt,
    preserve active reservation, and re-raise CancelledError."""
    bot, conv, bp, db, _ = _create_test_environment()
    from app.models.conversation import Message, MessageSenderType

    visitor_msg = Message(
        id=uuid.uuid4(),
        conversation_id=conv.id,
        sender_type=MessageSenderType.visitor,
        content="Cancel mid-flight",
    )
    db.messages[visitor_msg.id] = visitor_msg

    started = asyncio.Event()

    class HangingProvider(BaseLLMProvider):
        provider_name = "groq"

        async def generate_reply(self, *args, **kwargs) -> LLMResponse:
            started.set()
            await asyncio.sleep(10)
            raise AssertionError("Should have been cancelled")

    with patch("app.services.llm.orchestrator.settings") as orch_settings:
        orch_settings.llm_provider = "groq"
        orch_settings.llm_model = "openai/gpt-oss-120b"
        orch_settings.llm_max_context_messages = 10
        orch_settings.llm_temperature = 0.7
        orch_settings.llm_max_output_tokens = 1000
        orch_settings.llm_timeout_seconds = 10.0

        task_coro = asyncio.create_task(
            orchestrate_assistant_reply(
                db,
                chatbot=bot,
                conversation_id=conv.id,
                visitor_message=visitor_msg,
                pricing=GROQ_GPT_OSS_120B_PRICING,
                provider=HangingProvider(),
            )
        )
        await started.wait()
        task_coro.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_coro

    task_rec = list(db.tasks.values())[0]
    attempt_rec = list(db.attempts.values())[0]
    reservation_rec = list(db.reservations.values())[0]

    assert task_rec.status == GenerationTaskStatus.reconciliation_needed
    assert attempt_rec.status == GenerationAttemptStatus.ambiguous
    assert attempt_rec.error_type == "CancelledError"
    assert reservation_rec.status == ReservationStatus.active
    assert bp.tokens_reserved > 0
    assert len(db.usage_logs) == 0


@pytest.mark.asyncio
async def test_cancellation_during_transaction2_quarantines_and_reraises() -> None:
    """asyncio.CancelledError during Transaction 2 settlement must quarantine task/attempt,
    preserve active reservation, and re-raise CancelledError."""
    bot, conv, bp, db, _ = _create_test_environment()
    from app.models.conversation import Message, MessageSenderType

    visitor_msg = Message(
        id=uuid.uuid4(),
        conversation_id=conv.id,
        sender_type=MessageSenderType.visitor,
        content="Cancel in Transaction 2",
    )
    db.messages[visitor_msg.id] = visitor_msg

    class FastProvider(BaseLLMProvider):
        provider_name = "groq"

        async def generate_reply(self, *args, **kwargs) -> LLMResponse:
            return LLMResponse(
                content="Fast reply",
                model="openai/gpt-oss-120b",
                usage=LLMUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                latency_ms=50,
                request_id="req_cancel_tx2",
            )

    async def cancel_in_settle(*args, **kwargs):
        raise asyncio.CancelledError()

    with patch("app.services.llm.orchestrator.settings") as orch_settings, patch(
        "app.services.llm.orchestrator.settle_reservation",
        new=cancel_in_settle,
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
                conversation_id=conv.id,
                visitor_message=visitor_msg,
                pricing=GROQ_GPT_OSS_120B_PRICING,
                provider=FastProvider(),
            )

    task_rec = list(db.tasks.values())[0]
    attempt_rec = list(db.attempts.values())[0]
    reservation_rec = list(db.reservations.values())[0]

    assert task_rec.status == GenerationTaskStatus.reconciliation_needed
    assert attempt_rec.status == GenerationAttemptStatus.ambiguous
    assert attempt_rec.error_type == "CancelledError"
    assert reservation_rec.status == ReservationStatus.active
    assert len(db.usage_logs) == 0


@pytest.mark.asyncio
async def test_cancellation_respects_lease_fencing_when_already_taken_over() -> None:
    """If another worker already took over the task lease before cancellation quarantine,
    the cancelled worker must mark its attempt stale_received rather than overwriting the new lease."""
    bot, conv, bp, db, _ = _create_test_environment()
    from app.models.conversation import Message, MessageSenderType

    visitor_msg = Message(
        id=uuid.uuid4(),
        conversation_id=conv.id,
        sender_type=MessageSenderType.visitor,
        content="Cancel with stolen lease",
    )
    db.messages[visitor_msg.id] = visitor_msg

    stolen_lease = uuid.uuid4()

    class LeaseStealingProvider(BaseLLMProvider):
        provider_name = "groq"

        async def generate_reply(self, *args, **kwargs) -> LLMResponse:
            # Simulate another worker taking over the lease while we were in-flight
            for t in db.tasks.values():
                t.lease_token = stolen_lease
            raise asyncio.CancelledError()

    with patch("app.services.llm.orchestrator.settings") as orch_settings:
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
                conversation_id=conv.id,
                visitor_message=visitor_msg,
                pricing=GROQ_GPT_OSS_120B_PRICING,
                provider=LeaseStealingProvider(),
            )

    task_rec = list(db.tasks.values())[0]
    attempt_rec = list(db.attempts.values())[0]
    assert task_rec.lease_token == stolen_lease
    assert attempt_rec.status == GenerationAttemptStatus.stale_received


@pytest.mark.asyncio
async def test_stage3b2b_cached_tokens_settled_and_preserved_on_quarantine() -> None:
    """Cached tokens settle at split rate and are preserved on attempt across quarantine paths."""
    from app.models.conversation import Message, MessageSenderType

    # 1. Successful settlement with cached_prompt_tokens > 0
    bot, conv, bp, db, _ = _create_test_environment()
    visitor_msg = Message(
        id=uuid.uuid4(),
        conversation_id=conv.id,
        sender_type=MessageSenderType.visitor,
        content="Cached turn",
    )
    db.messages[visitor_msg.id] = visitor_msg

    class CachedGroqProvider(BaseLLMProvider):
        provider_name = "groq"

        async def generate_reply(self, *args, **kwargs) -> LLMResponse:
            return LLMResponse(
                content="Cached reply",
                model="openai/gpt-oss-120b",
                usage=LLMUsage(
                    prompt_tokens=1000,
                    completion_tokens=100,
                    total_tokens=1100,
                    cached_prompt_tokens=600,
                ),
                latency_ms=42,
                request_id="req_cached_1",
            )

    with patch("app.services.llm.orchestrator.settings") as orch_settings:
        orch_settings.llm_provider = "groq"
        orch_settings.llm_model = "openai/gpt-oss-120b"
        orch_settings.llm_max_context_messages = 10
        orch_settings.llm_temperature = 0.7
        orch_settings.llm_max_output_tokens = 1000
        orch_settings.llm_timeout_seconds = 10.0

        res = await orchestrate_assistant_reply(
            db,
            chatbot=bot,
            conversation_id=conv.id,
            visitor_message=visitor_msg,
            pricing=GROQ_GPT_OSS_120B_PRICING,
            provider=CachedGroqProvider(),
        )

    assert res.status == GenerationStatus.completed
    # uncached 400*150k/1M = 60 + cached 600*75k/1M = 45 + out 100*600k/1M = 60 -> 165
    assert res.cost_micros == 165
    assert res.usage_log is not None
    assert res.usage_log.cached_prompt_tokens == 600
    assert res.attempt is not None
    assert res.attempt.cached_prompt_tokens == 600

    # 2. Settlement failure quarantine preserves attempt.cached_prompt_tokens
    bot2, conv2, _, db2, _ = _create_test_environment()
    msg2 = Message(
        id=uuid.uuid4(),
        conversation_id=conv2.id,
        sender_type=MessageSenderType.visitor,
        content="Settle fail",
    )
    db2.messages[msg2.id] = msg2
    with patch("app.services.llm.orchestrator.settings") as orch_settings, \
         patch(
             "app.services.llm.orchestrator.settle_reservation",
             new=AsyncMock(return_value=SettlementResult(success=False, message="forced settle failure")),
         ):
        orch_settings.llm_provider = "groq"
        orch_settings.llm_model = "openai/gpt-oss-120b"
        orch_settings.llm_max_context_messages = 10
        orch_settings.llm_temperature = 0.7
        orch_settings.llm_max_output_tokens = 1000
        orch_settings.llm_timeout_seconds = 10.0
        res2 = await orchestrate_assistant_reply(
            db2,
            chatbot=bot2,
            conversation_id=conv2.id,
            visitor_message=msg2,
            pricing=GROQ_GPT_OSS_120B_PRICING,
            provider=CachedGroqProvider(),
        )
    assert res2.status == GenerationStatus.failed
    assert res2.attempt is not None
    assert res2.attempt.cached_prompt_tokens == 600

    # 3. Transaction 2 exception fallback preserves a_rec.cached_prompt_tokens
    bot3, conv3, _, db3, _ = _create_test_environment()
    msg3 = Message(
        id=uuid.uuid4(),
        conversation_id=conv3.id,
        sender_type=MessageSenderType.visitor,
        content="Tx2 error",
    )
    db3.messages[msg3.id] = msg3
    with patch("app.services.llm.orchestrator.settings") as orch_settings, \
         patch("app.services.llm.orchestrator.settle_reservation", new=AsyncMock(side_effect=RuntimeError("db boom"))):
        orch_settings.llm_provider = "groq"
        orch_settings.llm_model = "openai/gpt-oss-120b"
        orch_settings.llm_max_context_messages = 10
        orch_settings.llm_temperature = 0.7
        orch_settings.llm_max_output_tokens = 1000
        orch_settings.llm_timeout_seconds = 10.0
        res3 = await orchestrate_assistant_reply(
            db3,
            chatbot=bot3,
            conversation_id=conv3.id,
            visitor_message=msg3,
            pricing=GROQ_GPT_OSS_120B_PRICING,
            provider=CachedGroqProvider(),
        )
    assert res3.status == GenerationStatus.failed
    assert res3.attempt is not None
    assert res3.attempt.cached_prompt_tokens == 600
