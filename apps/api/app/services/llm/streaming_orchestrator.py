"""Streaming/SSE AI generation orchestrator (Stage F.4.6).

Reuses the existing non-streaming security, entitlement, accounting, task-lease,
and reconciliation architecture without modifying database schemas or activating
production feature flags.

SSE Event Contract (visitor-safe, zero internal/secret/billing leakage):
- ``stream_started``: ``{conversation_id, visitor_message_id, task_id}``
- ``text_delta``: ``{text}``
- ``completed``: ``{assistant_message_id, content, generation_status, is_idempotent_replay}``
- ``error``: ``{generation_status, error}``

Guarantees:
- Exactly one terminal event (``completed`` or ``error``).
- Provider streaming always runs strictly outside DB transactions/locks using
  ``contextlib.aclosing``.
- Client disconnect / ``asyncio.CancelledError`` after dispatch quarantines the
  task and retains any managed credit reservation (never assumes zero usage).
- Missing terminal usage retains reservations and routes to
  ``reconciliation_needed``.
- Stale workers are fenced before persisting assistant replies.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import contextlib
from datetime import datetime, timedelta, timezone
import json
import logging
from typing import TYPE_CHECKING, Any
import uuid

import httpx
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.billing import OrganizationBillingPeriod, ReservationStatus, UsageReservation
from app.models.chatbot import Chatbot
from app.models.conversation import Message, MessageSenderType
from app.models.generation import GenerationTask, GenerationTaskStatus
from app.models.generation_attempt import GenerationAttemptStatus, GenerationTaskAttempt
from app.schemas.conversation import GenerationStatus
from app.security.byok_encryption import KeyEncryptionKeyProvider
from app.services.billing.accounting import (
    AccountingErrorCode,
    release_reservation,
    reserve_usage,
    settle_reservation,
)
from app.services.billing.pricing import (
    DEV_MOCK_PRICING_VERSION,
    GROQ_PRICING_VERSION,
    ModelPricing,
    calculate_turn_cost,
    get_model_pricing,
)
from app.services.llm.base import (
    BaseLLMProvider,
    LLMConfigurationError,
    LLMProviderError,
    LLMResponse,
    LLMStreamEvent,
    LLMTimeoutError,
)
from app.services.llm.context import (
    PROVIDER_OVERHEAD_SAFETY_MARGIN_TOKENS,
    ContextBudgetExceededError,
    apply_input_token_budget,
    build_conversation_context,
    validate_minimum_input_budget,
)
from app.services.llm.entitlements import (
    BYOKProviderConfig,
    InferenceEntitlementMode,
    OrganizationEntitlement,
    TrialCreditStatus,
    resolve_organization_llm_entitlement,
    resolve_provider_for_entitlement,
)
from app.services.llm.managed_turn import (
    ManagedTurnOutcome,
    ManagedTurnStatus,
    execute_byok_accounting_bypass,
    stream_managed_gemini_turn,
)
from app.services.llm.orchestrator import (
    OrchestratorErrorCode,
    _map_entitlement_block_to_error_code,
    _quarantine_on_cancel,
    _resolve_provider_name,
    _sanitize_pre_dispatch_error,
)
from app.services.llm.provider_factory import resolve_authorized_llm_provider
from app.services.llm.runtime_resolver import resolve_chatbot_authorized_provider
from app.services.llm.service import get_llm_provider

if TYPE_CHECKING:
    from app.services.billing.credit_conversion import CreditRateSchedule
    from app.services.billing.credit_coordinator import (
        BYOKNoDebitResult,
        CreditCoordinator,
    )
    from app.services.billing.credit_ledger.contract import VerifiedTenantContext

logger = logging.getLogger(__name__)

SSE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def format_sse_event(event: str, data: dict[str, Any]) -> str:
    """Serialize one SSE frame safely using JSON so newlines cannot break framing."""
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {payload}\n\n"


def _public_error_for_code(error_code: OrchestratorErrorCode) -> str:
    if error_code in (
        OrchestratorErrorCode.QUOTA_EXHAUSTED,
        OrchestratorErrorCode.SPENDING_CAP_EXHAUSTED,
    ):
        return "The AI assistant is currently unavailable due to usage limits. Your message was saved."
    if error_code in (
        OrchestratorErrorCode.NO_ACTIVE_BILLING_PERIOD,
        OrchestratorErrorCode.SUBSCRIPTION_INACTIVE,
        OrchestratorErrorCode.GRACE_PERIOD_EXPIRED,
        OrchestratorErrorCode.SUBSCRIPTION_NOT_FOUND,
        OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED,
        OrchestratorErrorCode.BYOK_NOT_CONFIGURED,
        OrchestratorErrorCode.TRIAL_EXPIRED,
        OrchestratorErrorCode.TRIAL_CREDITS_EXHAUSTED,
        OrchestratorErrorCode.MANAGED_GEMINI_NOT_CONFIGURED,
        OrchestratorErrorCode.MANAGED_CREDITS_EXHAUSTED,
        OrchestratorErrorCode.SESSION_LIMIT_REACHED,
    ):
        return "The AI assistant is currently unavailable due to organization service limits. Your message was saved."
    if error_code in (
        OrchestratorErrorCode.PROVIDER_TIMEOUT,
        OrchestratorErrorCode.TASK_QUARANTINED,
    ):
        return "The AI assistant timed out while generating a response. Your message was saved."
    if error_code == OrchestratorErrorCode.CONTEXT_BUDGET_EXCEEDED:
        return (
            "Your message could not be processed because the request exceeds the "
            "supported context size. Please shorten your message and try again. "
            "Your message was saved."
        )
    return "The AI assistant is temporarily unavailable. Your message was saved."


def _error_event(
    error_code: OrchestratorErrorCode,
    *,
    generation_status: str = GenerationStatus.failed.value,
) -> dict[str, Any]:
    return {
        "event": "error",
        "data": {
            "generation_status": generation_status,
            "error": _public_error_for_code(error_code),
        },
    }


async def stream_assistant_reply(
    db: AsyncSession,
    *,
    chatbot: Chatbot,
    conversation_id: uuid.UUID,
    visitor_message: Message,
    pricing: ModelPricing | None = None,
    provider: BaseLLMProvider | None = None,
    lease_duration_seconds: int = 60,
    max_task_attempts: int = 3,
    now: datetime | None = None,
    expected_tenant_org_id: uuid.UUID | None = None,
    trial_credit_status: TrialCreditStatus | None = None,
    byok_config: BYOKProviderConfig | None = None,
    requested_provider: str | None = None,
    byok_provider_factory: Any = None,
    credit_coordinator: CreditCoordinator | None = None,
    credit_rate_schedule: CreditRateSchedule | None = None,
    reservation_micro_credits: int | None = None,
    tenant_context: VerifiedTenantContext | None = None,
    managed_gemini_api_key: SecretStr | None = None,
    kek_provider: KeyEncryptionKeyProvider | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Orchestrate a durable, fenced, billing-aware streaming assistant turn."""
    current_time = now or datetime.now(timezone.utc)
    correlation_key = f"reply:{visitor_message.id}"

    # -------------------------------------------------------------------------
    # PHASE 0: Unconditional Production Boundary
    # -------------------------------------------------------------------------
    is_prod_env = (getattr(settings, "environment", "") or "").strip().lower() == "production"
    if is_prod_env and provider is not None:
        yield _error_event(OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED)
        return

    if is_prod_env:
        bot_org_id = getattr(chatbot, "organization_id", None) if chatbot is not None else None
        if not isinstance(bot_org_id, uuid.UUID):
            yield _error_event(OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED)
            return
        if not isinstance(expected_tenant_org_id, uuid.UUID) or expected_tenant_org_id != bot_org_id:
            yield _error_event(OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED)
            return

    # -------------------------------------------------------------------------
    # PHASE 1: Idempotency Replay Check
    # -------------------------------------------------------------------------
    stmt_existing_reply = select(Message).where(
        Message.conversation_id == conversation_id,
        Message.client_message_id == correlation_key,
    )
    existing_reply = (await db.execute(stmt_existing_reply)).scalar_one_or_none()
    if existing_reply is not None:
        existing_task = (
            await db.execute(
                select(GenerationTask).where(GenerationTask.visitor_message_id == visitor_message.id)
            )
        ).scalar_one_or_none()
        yield {
            "event": "stream_started",
            "data": {
                "conversation_id": str(conversation_id),
                "visitor_message_id": str(visitor_message.id),
                "task_id": str(existing_task.id) if existing_task else None,
            },
        }
        yield {
            "event": "completed",
            "data": {
                "assistant_message_id": str(existing_reply.id),
                "content": existing_reply.content,
                "generation_status": GenerationStatus.completed.value,
                "is_idempotent_replay": True,
            },
        }
        return

    if settings.llm_provider.strip().lower() == "disabled":
        yield {
            "event": "stream_started",
            "data": {
                "conversation_id": str(conversation_id),
                "visitor_message_id": str(visitor_message.id),
                "task_id": None,
            },
        }
        yield _error_event(
            OrchestratorErrorCode.PROVIDER_ERROR,
            generation_status=GenerationStatus.skipped.value,
        )
        return

    # -------------------------------------------------------------------------
    # PHASE 1b: Active Billing Period & Authoritative Entitlement Resolution
    # -------------------------------------------------------------------------
    billing_period = (
        await db.execute(
            select(OrganizationBillingPeriod).where(
                OrganizationBillingPeriod.organization_id == chatbot.organization_id,
                OrganizationBillingPeriod.is_active == True,
            )
        )
    ).scalar_one_or_none()
    if billing_period is None:
        yield _error_event(OrchestratorErrorCode.NO_ACTIVE_BILLING_PERIOD)
        return

    resolved_entitled_provider: BaseLLMProvider | None = None
    entitlement: OrganizationEntitlement | None = None
    byok_accounting_result: BYOKNoDebitResult | None = None
    managed_gemini_runtime_on = getattr(settings, "managed_gemini_runtime_enabled", False) is True
    credit_ledger_on = getattr(settings, "credit_ledger_enabled", False) is True

    explicit_entitlement_check = any(
        x is not None
        for x in (
            expected_tenant_org_id,
            trial_credit_status,
            byok_config,
            requested_provider,
            byok_provider_factory,
        )
    )
    enforce_entitlements = (
        is_prod_env
        or managed_gemini_runtime_on
        or explicit_entitlement_check
        or (provider is None and settings.llm_provider.strip().lower() not in ("mock", "disabled"))
    )

    if enforce_entitlements:
        use_chatbot_config_resolver = (
            managed_gemini_runtime_on
            and provider is None
            and byok_config is None
            and requested_provider is None
            and byok_provider_factory is None
        )
        if use_chatbot_config_resolver:
            if not isinstance(expected_tenant_org_id, uuid.UUID):
                yield _error_event(OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED)
                return
            if expected_tenant_org_id != chatbot.organization_id:
                yield _error_event(OrchestratorErrorCode.INVALID_OWNERSHIP)
                return
            try:
                entitlement, resolved_entitled_provider = await resolve_chatbot_authorized_provider(
                    db,
                    chatbot_id=chatbot.id,
                    expected_tenant_org_id=expected_tenant_org_id,
                    billing_period=billing_period,
                    trial_credit_status=trial_credit_status,
                    managed_gemini_api_key=managed_gemini_api_key,
                    kek_provider=kek_provider,
                    transport=transport,
                    now=current_time,
                )
            except LLMConfigurationError:
                yield _error_event(OrchestratorErrorCode.MANAGED_GEMINI_NOT_CONFIGURED)
                return
        else:
            entitlement = await resolve_organization_llm_entitlement(
                db,
                organization_id=chatbot.organization_id,
                expected_tenant_org_id=expected_tenant_org_id,
                billing_period=billing_period,
                trial_credit_status=trial_credit_status,
                byok_config=byok_config,
                requested_provider=requested_provider,
                now=current_time,
            )
            if not entitlement.is_allowed:
                yield _error_event(_map_entitlement_block_to_error_code(entitlement.block_reason))
                return
            if provider is not None:
                injected_name = _resolve_provider_name(provider)
                if injected_name not in entitlement.permitted_providers:
                    yield _error_event(OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED)
                    return
            elif is_prod_env or settings.llm_provider.strip().lower() != "mock":
                try:
                    if (
                        entitlement.mode == InferenceEntitlementMode.PAID_BYOK
                        and byok_provider_factory is None
                    ):
                        resolved_entitled_provider = await resolve_authorized_llm_provider(
                            db,
                            entitlement=entitlement,
                            expected_organization_id=chatbot.organization_id,
                        )
                    else:
                        resolved_entitled_provider = resolve_provider_for_entitlement(
                            entitlement,
                            byok_provider_factory=byok_provider_factory,
                        )
                except LLMConfigurationError:
                    yield _error_event(
                        OrchestratorErrorCode.BYOK_NOT_CONFIGURED
                        if entitlement.mode == InferenceEntitlementMode.PAID_BYOK
                        else OrchestratorErrorCode.PRE_DISPATCH_FAILURE
                    )
                    return

        if entitlement.mode == InferenceEntitlementMode.PAID_BYOK:
            byok_accounting_result = execute_byok_accounting_bypass(entitlement)
            _ = byok_accounting_result
        elif entitlement.mode == InferenceEntitlementMode.PAID_MANAGED_GEMINI:
            if (
                not credit_ledger_on
                or credit_coordinator is None
                or credit_rate_schedule is None
                or credit_rate_schedule.is_active is not True
                or isinstance(reservation_micro_credits, bool)
                or not isinstance(reservation_micro_credits, int)
                or reservation_micro_credits <= 0
            ):
                yield _error_event(OrchestratorErrorCode.MANAGED_GEMINI_NOT_CONFIGURED)
                return
            if tenant_context is None or tenant_context.organization_id != chatbot.organization_id:
                yield _error_event(OrchestratorErrorCode.INVALID_OWNERSHIP)
                return

    is_paid_byok_mode = (
        entitlement is not None and entitlement.mode == InferenceEntitlementMode.PAID_BYOK
    )
    is_paid_managed_gemini_mode = (
        entitlement is not None and entitlement.mode == InferenceEntitlementMode.PAID_MANAGED_GEMINI
    )

    if resolved_entitled_provider is not None:
        effective_provider_name = _resolve_provider_name(resolved_entitled_provider)
        effective_model_name = (
            getattr(resolved_entitled_provider, "model_name", None)
            or (
                entitlement.byok_config.model_name
                if entitlement and entitlement.byok_config
                else settings.llm_model
            )
        )
    elif provider is not None:
        effective_provider_name = _resolve_provider_name(provider)
        effective_model_name = getattr(provider, "model_name", None) or settings.llm_model
    elif (
        entitlement is not None
        and entitlement.mode == InferenceEntitlementMode.PAID_BYOK
        and entitlement.byok_config is not None
    ):
        effective_provider_name = entitlement.byok_config.provider_name.strip().lower()
        effective_model_name = entitlement.byok_config.model_name.strip()
    else:
        effective_provider_name = settings.llm_provider.strip().lower()
        effective_model_name = settings.llm_model

    # Pricing resolution (fails closed for missing/mismatched pricing)
    if is_paid_managed_gemini_mode and credit_rate_schedule is not None:
        resolved_pricing = pricing or ModelPricing(
            model_name=credit_rate_schedule.model_name,
            pricing_version=credit_rate_schedule.pricing_version,
            input_rate_micros_per_million=credit_rate_schedule.input_rate_micros_per_million,
            cached_input_rate_micros_per_million=credit_rate_schedule.cached_input_rate_micros_per_million,
            output_rate_micros_per_million=credit_rate_schedule.output_rate_micros_per_million,
            max_input_tokens=16384,
            max_output_tokens=max(1, int(settings.llm_max_output_tokens)),
        )
    elif pricing is not None:
        if is_paid_byok_mode and (
            pricing.pricing_version == GROQ_PRICING_VERSION
            or (effective_model_name and pricing.model_name != effective_model_name)
        ):
            yield _error_event(OrchestratorErrorCode.PRE_DISPATCH_FAILURE)
            return
        resolved_pricing = pricing
    elif is_paid_byok_mode:
        yield _error_event(OrchestratorErrorCode.PRE_DISPATCH_FAILURE)
        return
    else:
        try:
            pricing_version = (
                GROQ_PRICING_VERSION
                if effective_provider_name == "groq"
                else DEV_MOCK_PRICING_VERSION
            )
            resolved_pricing = get_model_pricing(effective_model_name, pricing_version)
        except Exception:
            yield _error_event(OrchestratorErrorCode.PRE_DISPATCH_FAILURE)
            return

    if isinstance(visitor_message.content, str):
        sys_instructions = chatbot.instructions if isinstance(chatbot.instructions, str) else None
        try:
            validate_minimum_input_budget(
                system_prompt=sys_instructions,
                current_message_content=visitor_message.content,
                max_input_tokens=resolved_pricing.max_input_tokens,
                safety_margin_tokens=PROVIDER_OVERHEAD_SAFETY_MARGIN_TOKENS,
            )
        except ContextBudgetExceededError:
            yield _error_event(OrchestratorErrorCode.CONTEXT_BUDGET_EXCEEDED)
            return

    # -------------------------------------------------------------------------
    # PHASE 2: Task Acquisition & Lease Fencing (Transaction 1)
    # -------------------------------------------------------------------------
    worker_lease_token = uuid.uuid4()
    lease_expires = current_time + timedelta(seconds=lease_duration_seconds)

    stmt_task = (
        select(GenerationTask)
        .where(GenerationTask.visitor_message_id == visitor_message.id)
        .with_for_update()
    )
    task = (await db.execute(stmt_task)).scalar_one_or_none()

    if task is None:
        task = GenerationTask(
            id=uuid.uuid4(),
            conversation_id=conversation_id,
            visitor_message_id=visitor_message.id,
            organization_id=chatbot.organization_id,
            billing_period_id=billing_period.id,
            status=GenerationTaskStatus.pending,
            lease_token=worker_lease_token,
            lease_version=1,
            lease_expires_at=lease_expires,
            attempts=0,
            max_attempts=max_task_attempts,
        )
        db.add(task)
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            task = (await db.execute(stmt_task)).scalar_one_or_none()
            if task is None:
                yield _error_event(OrchestratorErrorCode.INTERNAL_ERROR)
                return

    if task.organization_id != chatbot.organization_id or task.conversation_id != conversation_id:
        yield _error_event(OrchestratorErrorCode.INVALID_OWNERSHIP)
        return

    if task.status == GenerationTaskStatus.completed:
        completed_msg = (await db.execute(stmt_existing_reply)).scalar_one_or_none()
        if completed_msg is not None:
            yield {
                "event": "stream_started",
                "data": {
                    "conversation_id": str(conversation_id),
                    "visitor_message_id": str(visitor_message.id),
                    "task_id": str(task.id),
                },
            }
            yield {
                "event": "completed",
                "data": {
                    "assistant_message_id": str(completed_msg.id),
                    "content": completed_msg.content,
                    "generation_status": GenerationStatus.completed.value,
                    "is_idempotent_replay": True,
                },
            }
            return
        yield _error_event(OrchestratorErrorCode.TASK_QUARANTINED)
        return

    if task.status == GenerationTaskStatus.reconciliation_needed:
        yield _error_event(OrchestratorErrorCode.TASK_QUARANTINED)
        return

    if task.status != GenerationTaskStatus.pending:
        yield _error_event(OrchestratorErrorCode.TASK_IN_PROGRESS)
        return

    if task.lease_token != worker_lease_token:
        if task.lease_expires_at > current_time:
            yield _error_event(OrchestratorErrorCode.TASK_IN_PROGRESS)
            return
        existing_attempts = (
            await db.execute(
                select(GenerationTaskAttempt)
                .where(GenerationTaskAttempt.generation_task_id == task.id)
                .with_for_update()
            )
        ).scalars().all()
        in_flight = next(
            (
                a
                for a in existing_attempts
                if a.status in (GenerationAttemptStatus.dispatched, GenerationAttemptStatus.ambiguous)
            ),
            None,
        )
        if in_flight is not None:
            in_flight.status = GenerationAttemptStatus.ambiguous
            task.status = GenerationTaskStatus.reconciliation_needed
            task.last_error = "Previous worker lease expired during streaming dispatch"
            await db.commit()
            yield _error_event(OrchestratorErrorCode.TASK_QUARANTINED)
            return
        for a in existing_attempts:
            if a.status == GenerationAttemptStatus.claimed:
                a.status = GenerationAttemptStatus.failed
                a.error_message = "Previous worker crashed before dispatch commitment"
        task.lease_token = worker_lease_token
        task.lease_version += 1
        task.lease_expires_at = lease_expires
        await db.flush()

    # Legacy token reservation (skipped for PAID_MANAGED_GEMINI which uses CreditCoordinator)
    active_reservation: UsageReservation | None = None
    if not is_paid_managed_gemini_mode:
        active_reservation = (
            await db.execute(
                select(UsageReservation).where(
                    UsageReservation.generation_task_id == task.id,
                    UsageReservation.status == ReservationStatus.active,
                )
            )
        ).scalar_one_or_none()
        if active_reservation is None:
            reserve_result = await reserve_usage(
                db,
                organization_id=chatbot.organization_id,
                task_id=task.id,
                billing_period_id=task.billing_period_id,
                pricing=resolved_pricing,
                now=current_time,
            )
            if not reserve_result.success:
                task.status = GenerationTaskStatus.failed
                task.last_error = f"Reservation failed: {reserve_result.message}"
                await db.commit()
                err_code = OrchestratorErrorCode.QUOTA_EXHAUSTED
                if reserve_result.error_code == AccountingErrorCode.SPENDING_CAP_EXHAUSTED:
                    err_code = OrchestratorErrorCode.SPENDING_CAP_EXHAUSTED
                elif reserve_result.error_code == AccountingErrorCode.SUBSCRIPTION_INACTIVE:
                    err_code = OrchestratorErrorCode.SUBSCRIPTION_INACTIVE
                elif reserve_result.error_code == AccountingErrorCode.GRACE_PERIOD_EXPIRED:
                    err_code = OrchestratorErrorCode.GRACE_PERIOD_EXPIRED
                elif reserve_result.error_code == AccountingErrorCode.SUBSCRIPTION_NOT_FOUND:
                    err_code = OrchestratorErrorCode.SUBSCRIPTION_NOT_FOUND
                yield _error_event(err_code)
                return
            active_reservation = reserve_result.reservation

    # Allocate attempt
    current_max_num = (
        await db.execute(
            select(func.coalesce(func.max(GenerationTaskAttempt.attempt_number), 0)).where(
                GenerationTaskAttempt.generation_task_id == task.id
            )
        )
    ).scalar() or 0
    next_attempt_number = current_max_num + 1

    if next_attempt_number > task.max_attempts:
        if active_reservation is not None:
            await release_reservation(
                db,
                reservation_id=active_reservation.id,
                organization_id=chatbot.organization_id,
                now=current_time,
            )
        task.status = GenerationTaskStatus.failed
        task.last_error = f"Exceeded maximum attempt limit ({task.max_attempts})"
        await db.commit()
        yield _error_event(OrchestratorErrorCode.MAX_ATTEMPTS_EXCEEDED)
        return

    resolved_provider_name = _resolve_provider_name(provider or resolved_entitled_provider)
    attempt = GenerationTaskAttempt(
        id=uuid.uuid4(),
        generation_task_id=task.id,
        attempt_number=next_attempt_number,
        lease_token=task.lease_token,
        status=GenerationAttemptStatus.claimed,
        provider=resolved_provider_name,
        model=resolved_pricing.model_name,
    )
    task.attempts = next_attempt_number
    db.add(attempt)
    await db.flush()

    try:
        raw_context_messages = await build_conversation_context(
            db=db,
            chatbot=chatbot,
            conversation_id=conversation_id,
            current_message=visitor_message,
            max_context_messages=settings.llm_max_context_messages,
        )
        context_messages, bounded_system_prompt = apply_input_token_budget(
            messages=raw_context_messages,
            system_prompt=chatbot.instructions,
            max_input_tokens=resolved_pricing.max_input_tokens,
            safety_margin_tokens=PROVIDER_OVERHEAD_SAFETY_MARGIN_TOKENS,
        )
    except Exception as exc:
        sanitized_error = _sanitize_pre_dispatch_error(exc)
        attempt.status = GenerationAttemptStatus.failed
        attempt.error_type = type(exc).__name__
        attempt.error_message = sanitized_error
        if active_reservation is not None:
            await release_reservation(
                db,
                reservation_id=active_reservation.id,
                organization_id=chatbot.organization_id,
                now=current_time,
            )
        task.status = GenerationTaskStatus.failed
        task.last_error = sanitized_error
        await db.commit()
        yield _error_event(OrchestratorErrorCode.PRE_DISPATCH_FAILURE)
        return

    if task.lease_token != worker_lease_token or task.lease_expires_at <= current_time:
        attempt.status = GenerationAttemptStatus.failed
        attempt.error_message = "Worker lease expired before streaming dispatch commitment"
        if active_reservation is not None:
            await release_reservation(
                db,
                reservation_id=active_reservation.id,
                organization_id=chatbot.organization_id,
                now=current_time,
            )
        task.status = GenerationTaskStatus.failed
        task.last_error = "Worker lease expired prior to dispatch"
        await db.commit()
        yield _error_event(OrchestratorErrorCode.STALE_LEASE_FENCED)
        return

    attempt.status = GenerationAttemptStatus.dispatched
    attempt.dispatched_at = current_time
    task_id = task.id
    attempt_id = attempt.id
    # Commit Transaction 1 BEFORE any provider network I/O
    await db.commit()

    yield {
        "event": "stream_started",
        "data": {
            "conversation_id": str(conversation_id),
            "visitor_message_id": str(visitor_message.id),
            "task_id": str(task_id),
        },
    }

    # -------------------------------------------------------------------------
    # PHASE 3: Provider Streaming (strictly outside DB locks/transactions)
    # -------------------------------------------------------------------------
    if is_prod_env:
        if resolved_entitled_provider is None:
            raise LLMConfigurationError("No authorized organization provider resolved for production stream.")
        active_provider = resolved_entitled_provider
    else:
        active_provider = provider or resolved_entitled_provider or get_llm_provider()
    resolved_provider_name = _resolve_provider_name(active_provider)

    managed_turn_outcome: ManagedTurnOutcome | None = None
    llm_response: LLMResponse | None = None
    stream_error: Exception | None = None
    chunks: list[str] = []
    final_event: LLMStreamEvent | None = None

    try:
        if is_paid_managed_gemini_mode:
            assert entitlement is not None
            assert credit_coordinator is not None
            assert tenant_context is not None
            assert credit_rate_schedule is not None
            assert reservation_micro_credits is not None
            m_iter = stream_managed_gemini_turn(
                entitlement=entitlement,
                provider=active_provider,
                coordinator=credit_coordinator,
                tenant=tenant_context,
                billing_period_id=task.billing_period_id,
                generation_task_id=task_id,
                attempt_number=next_attempt_number,
                schedule=credit_rate_schedule,
                reservation_micro_credits=reservation_micro_credits,
                messages=context_messages,
                system_prompt=bounded_system_prompt,
                temperature=settings.llm_temperature,
                max_tokens=min(settings.llm_max_output_tokens, resolved_pricing.max_output_tokens),
                timeout_seconds=settings.llm_timeout_seconds,
                db=db,
            )
            async with contextlib.aclosing(m_iter) as stream:
                async for item in stream:
                    if item.kind == "delta":
                        yield {"event": "text_delta", "data": {"text": item.text}}
                    elif item.kind == "outcome":
                        managed_turn_outcome = item.outcome
            llm_response = managed_turn_outcome.response if managed_turn_outcome else None
        else:
            p_iter = active_provider.stream_reply(
                messages=context_messages,
                system_prompt=bounded_system_prompt,
                temperature=settings.llm_temperature,
                max_tokens=min(settings.llm_max_output_tokens, resolved_pricing.max_output_tokens),
                timeout_seconds=settings.llm_timeout_seconds,
            )
            async with contextlib.aclosing(p_iter) as stream:
                async for event in stream:
                    if event.type == "text_delta" and event.text:
                        chunks.append(event.text)
                        yield {"event": "text_delta", "data": {"text": event.text}}
                    elif event.type == "done":
                        if final_event is None or (final_event.usage is None and event.usage is not None):
                            final_event = event
    except asyncio.CancelledError:
        logger.warning(
            "Streaming cancelled after dispatch for task %s; quarantining to reconciliation_needed",
            task_id,
        )
        await _quarantine_on_cancel(
            db,
            task_id=task_id,
            attempt_id=attempt_id,
            worker_lease_token=worker_lease_token,
            task_fallback=task,
            attempt_fallback=attempt,
            error_message="Streaming cancelled during provider request after dispatch",
        )
        raise
    except Exception as exc:
        stream_error = exc

    # -------------------------------------------------------------------------
    # PHASE 4: Fencing Check, Settlement, & Persistence (Transaction 2)
    # -------------------------------------------------------------------------
    actual_cost_micros = 0
    try:
        task2 = (
            await db.execute(select(GenerationTask).where(GenerationTask.id == task_id).with_for_update())
        ).scalar_one_or_none() or task
        attempt2 = (
            await db.execute(
                select(GenerationTaskAttempt).where(GenerationTaskAttempt.id == attempt_id).with_for_update()
            )
        ).scalar_one_or_none() or attempt

        if task2.lease_token != worker_lease_token:
            attempt2.status = GenerationAttemptStatus.stale_received
            attempt2.error_message = "Worker lease expired; fenced from streaming settlement"
            await db.commit()
            yield _error_event(OrchestratorErrorCode.STALE_LEASE_FENCED)
            return

        if is_paid_managed_gemini_mode:
            assert managed_turn_outcome is not None
            if managed_turn_outcome.status != ManagedTurnStatus.COMPLETED:
                err_msg = managed_turn_outcome.error_message or "Managed Gemini stream did not complete."
                attempt2.provider = resolved_provider_name
                if managed_turn_outcome.status == ManagedTurnStatus.RECONCILIATION_REQUIRED:
                    if managed_turn_outcome.response is not None:
                        attempt2.status = GenerationAttemptStatus.completed
                        attempt2.completed_at = current_time
                        attempt2.response_content = managed_turn_outcome.response.content
                        attempt2.latency_ms = max(0, getattr(managed_turn_outcome.response, "latency_ms", 0))
                        attempt2.provider_request_id = getattr(managed_turn_outcome.response, "request_id", None)
                    else:
                        attempt2.status = GenerationAttemptStatus.ambiguous
                    task2.status = GenerationTaskStatus.reconciliation_needed
                    err_code = (
                        OrchestratorErrorCode.SETTLEMENT_FAILED
                        if managed_turn_outcome.response is not None
                        else OrchestratorErrorCode.TASK_QUARANTINED
                    )
                elif managed_turn_outcome.status == ManagedTurnStatus.INSUFFICIENT_CREDITS:
                    attempt2.status = GenerationAttemptStatus.failed
                    task2.status = GenerationTaskStatus.failed
                    err_code = OrchestratorErrorCode.MANAGED_CREDITS_EXHAUSTED
                elif managed_turn_outcome.status == ManagedTurnStatus.DEFINITE_PRE_DISPATCH_FAILURE:
                    attempt2.status = GenerationAttemptStatus.failed
                    task2.status = GenerationTaskStatus.failed
                    err_code = OrchestratorErrorCode.PROVIDER_ERROR
                else:
                    attempt2.status = GenerationAttemptStatus.failed
                    task2.status = GenerationTaskStatus.failed
                    err_code = OrchestratorErrorCode.MANAGED_GEMINI_NOT_CONFIGURED
                attempt2.error_message = err_msg
                task2.last_error = err_msg
                await db.commit()
                yield _error_event(err_code)
                return

            assert llm_response is not None
            assert llm_response.usage is not None
            attempt2.status = GenerationAttemptStatus.completed
            attempt2.completed_at = current_time
            attempt2.provider = resolved_provider_name
            attempt2.response_content = llm_response.content
            attempt2.prompt_tokens = llm_response.usage.prompt_tokens
            attempt2.cached_prompt_tokens = llm_response.usage.cached_prompt_tokens
            attempt2.cache_creation_5m_prompt_tokens = llm_response.usage.cache_creation_5m_prompt_tokens
            attempt2.cache_creation_1h_prompt_tokens = llm_response.usage.cache_creation_1h_prompt_tokens
            attempt2.completion_tokens = llm_response.usage.completion_tokens
            attempt2.cost_micros = 0
            attempt2.latency_ms = max(0, getattr(llm_response, "latency_ms", 0))
            attempt2.provider_request_id = getattr(llm_response, "request_id", None)

            assistant_msg = Message(
                id=uuid.uuid4(),
                conversation_id=conversation_id,
                sender_type=MessageSenderType.assistant,
                content=llm_response.content,
                client_message_id=correlation_key,
            )
            db.add(assistant_msg)
            task2.status = GenerationTaskStatus.completed
            try:
                await db.commit()
                await db.refresh(assistant_msg)
                yield {
                    "event": "completed",
                    "data": {
                        "assistant_message_id": str(assistant_msg.id),
                        "content": assistant_msg.content,
                        "generation_status": GenerationStatus.completed.value,
                        "is_idempotent_replay": False,
                    },
                }
                return
            except IntegrityError:
                await db.rollback()
                winner_msg = (await db.execute(stmt_existing_reply)).scalar_one_or_none()
                if winner_msg is not None:
                    yield {
                        "event": "completed",
                        "data": {
                            "assistant_message_id": str(winner_msg.id),
                            "content": winner_msg.content,
                            "generation_status": GenerationStatus.completed.value,
                            "is_idempotent_replay": True,
                        },
                    }
                    return
                raise

        # Non-managed (TRIAL_GROQ / PAID_BYOK) stream outcome
        if stream_error is not None:
            is_definite = len(chunks) == 0 and (
                isinstance(stream_error, LLMConfigurationError)
                or (
                    isinstance(stream_error, LLMProviderError)
                    and stream_error.is_definite_rejection is True
                )
            )
            if is_definite:
                attempt2.status = GenerationAttemptStatus.failed
                attempt2.error_type = type(stream_error).__name__
                attempt2.error_message = str(stream_error)
                task2.status = GenerationTaskStatus.failed
                task2.last_error = str(stream_error)
                current_res = (
                    await db.execute(
                        select(UsageReservation).where(
                            UsageReservation.generation_task_id == task2.id,
                            UsageReservation.status == ReservationStatus.active,
                        )
                    )
                ).scalar_one_or_none()
                if current_res is not None:
                    rel_res = await release_reservation(
                        db,
                        reservation_id=current_res.id,
                        organization_id=chatbot.organization_id,
                        now=current_time,
                    )
                    if not rel_res.success:
                        task2.status = GenerationTaskStatus.reconciliation_needed
                        task2.last_error = f"Definite rejection release failed: {rel_res.message}"
                if is_paid_byok_mode:
                    from app.services.billing.byok_usage import safe_record_byok_usage

                    await safe_record_byok_usage(
                        db,
                        organization_id=chatbot.organization_id,
                        chatbot_id=chatbot.id,
                        conversation_id=conversation_id,
                        request_correlation_id=correlation_key,
                        provider=resolved_provider_name,
                        model_name=resolved_pricing.model_name,
                        delivery_mode="streaming",
                        outcome="pre_dispatch_failure",
                        usage=None,
                        provider_error_class=type(stream_error).__name__,
                    )
                await db.commit()
                yield _error_event(OrchestratorErrorCode.PROVIDER_ERROR)
                return

            attempt2.status = GenerationAttemptStatus.ambiguous
            attempt2.error_type = type(stream_error).__name__
            attempt2.error_message = str(stream_error)
            task2.status = GenerationTaskStatus.reconciliation_needed
            task2.last_error = f"Uncertain streaming failure: {stream_error}"
            if is_paid_byok_mode:
                from app.services.billing.byok_usage import safe_record_byok_usage

                stream_outcome = (
                    "timeout_or_cancelled"
                    if isinstance(stream_error, LLMTimeoutError)
                    else ("partial_stream" if len(chunks) > 0 else "provider_failure")
                )
                await safe_record_byok_usage(
                    db,
                    organization_id=chatbot.organization_id,
                    chatbot_id=chatbot.id,
                    conversation_id=conversation_id,
                    request_correlation_id=correlation_key,
                    provider=resolved_provider_name,
                    model_name=resolved_pricing.model_name,
                    delivery_mode="streaming",
                    outcome=stream_outcome,
                    usage=None,
                    provider_error_class=type(stream_error).__name__,
                )
            await db.commit()
            yield _error_event(
                OrchestratorErrorCode.PROVIDER_TIMEOUT
                if isinstance(stream_error, LLMTimeoutError)
                else OrchestratorErrorCode.TASK_QUARANTINED
            )
            return

        if final_event is None or final_event.usage is None:
            attempt2.provider = resolved_provider_name
            attempt2.status = GenerationAttemptStatus.completed
            attempt2.completed_at = current_time
            attempt2.response_content = "".join(chunks)
            attempt2.error_message = "Stream ended without terminal usage event"
            task2.status = GenerationTaskStatus.reconciliation_needed
            task2.last_error = "Stream ended without terminal usage event; reservation retained"
            if is_paid_byok_mode:
                from app.services.billing.byok_usage import safe_record_byok_usage

                await safe_record_byok_usage(
                    db,
                    organization_id=chatbot.organization_id,
                    chatbot_id=chatbot.id,
                    conversation_id=conversation_id,
                    request_correlation_id=correlation_key,
                    provider=resolved_provider_name,
                    model_name=(final_event.model if final_event else None) or resolved_pricing.model_name,
                    delivery_mode="streaming",
                    outcome="partial_stream" if len(chunks) > 0 else "usage_missing_or_malformed",
                    usage=None,
                )
            await db.commit()
            yield _error_event(OrchestratorErrorCode.SETTLEMENT_FAILED)
            return

        usage = final_event.usage
        total_tokens = usage.prompt_tokens + usage.completion_tokens
        cost_est = calculate_turn_cost(
            pricing=resolved_pricing,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            cached_prompt_tokens=usage.cached_prompt_tokens,
            cache_creation_5m_prompt_tokens=usage.cache_creation_5m_prompt_tokens,
            cache_creation_1h_prompt_tokens=usage.cache_creation_1h_prompt_tokens,
        )
        actual_cost_micros = cost_est.total_cost_micros
        full_content = "".join(chunks)
        llm_response = LLMResponse(
            content=full_content,
            model=final_event.model or resolved_pricing.model_name,
            usage=usage,
            finish_reason=final_event.finish_reason or "stop",
            latency_ms=max(0, final_event.latency_ms),
            request_id=final_event.request_id,
        )

        current_res = (
            await db.execute(
                select(UsageReservation).where(
                    UsageReservation.generation_task_id == task2.id,
                    UsageReservation.status == ReservationStatus.active,
                )
            )
        ).scalar_one_or_none()
        if current_res is None:
            task2.status = GenerationTaskStatus.reconciliation_needed
            task2.last_error = "Active usage reservation missing at streaming settlement"
            await db.commit()
            yield _error_event(OrchestratorErrorCode.SETTLEMENT_FAILED)
            return

        settle_res = await settle_reservation(
            db,
            reservation_id=current_res.id,
            organization_id=chatbot.organization_id,
            actual_tokens=total_tokens,
            actual_cost_micros=actual_cost_micros,
            prompt_tokens=usage.prompt_tokens,
            cached_prompt_tokens=usage.cached_prompt_tokens,
            cache_creation_5m_prompt_tokens=usage.cache_creation_5m_prompt_tokens,
            cache_creation_1h_prompt_tokens=usage.cache_creation_1h_prompt_tokens,
            completion_tokens=usage.completion_tokens,
            pricing=resolved_pricing,
            provider=resolved_provider_name,
            model=llm_response.model,
            pricing_version=resolved_pricing.pricing_version,
            latency_ms=llm_response.latency_ms,
            now=current_time,
        )
        if not settle_res.success:
            attempt2.status = GenerationAttemptStatus.completed
            attempt2.completed_at = current_time
            attempt2.provider = resolved_provider_name
            attempt2.response_content = full_content
            attempt2.prompt_tokens = usage.prompt_tokens
            attempt2.completion_tokens = usage.completion_tokens
            attempt2.cost_micros = actual_cost_micros
            attempt2.latency_ms = llm_response.latency_ms
            attempt2.provider_request_id = llm_response.request_id
            task2.status = GenerationTaskStatus.reconciliation_needed
            task2.last_error = f"Streaming settlement failed: {settle_res.message}"
            await db.commit()
            yield _error_event(OrchestratorErrorCode.SETTLEMENT_FAILED)
            return

        attempt2.status = GenerationAttemptStatus.completed
        attempt2.completed_at = current_time
        attempt2.provider = resolved_provider_name
        attempt2.response_content = full_content
        attempt2.prompt_tokens = usage.prompt_tokens
        attempt2.cached_prompt_tokens = usage.cached_prompt_tokens
        attempt2.cache_creation_5m_prompt_tokens = usage.cache_creation_5m_prompt_tokens
        attempt2.cache_creation_1h_prompt_tokens = usage.cache_creation_1h_prompt_tokens
        attempt2.completion_tokens = usage.completion_tokens
        attempt2.cost_micros = actual_cost_micros
        attempt2.latency_ms = llm_response.latency_ms
        attempt2.provider_request_id = llm_response.request_id

        assistant_msg = Message(
            id=uuid.uuid4(),
            conversation_id=conversation_id,
            sender_type=MessageSenderType.assistant,
            content=full_content,
            client_message_id=correlation_key,
        )
        db.add(assistant_msg)
        if is_paid_byok_mode:
            from app.services.billing.byok_usage import safe_record_byok_usage

            _, byok_persist_err = await safe_record_byok_usage(
                db,
                organization_id=chatbot.organization_id,
                chatbot_id=chatbot.id,
                conversation_id=conversation_id,
                request_correlation_id=correlation_key,
                provider=resolved_provider_name,
                model_name=llm_response.model,
                delivery_mode="streaming",
                outcome="completed",
                usage=usage,
            )
            if byok_persist_err is not None:
                logger.warning(
                    "BYOK usage persistence failed after completed stream for task %s: %s",
                    task2.id,
                    type(byok_persist_err).__name__,
                )
        task2.status = GenerationTaskStatus.completed
        try:
            await db.commit()
            await db.refresh(assistant_msg)
            yield {
                "event": "completed",
                "data": {
                    "assistant_message_id": str(assistant_msg.id),
                    "content": assistant_msg.content,
                    "generation_status": GenerationStatus.completed.value,
                    "is_idempotent_replay": False,
                },
            }
        except IntegrityError:
            await db.rollback()
            winner_msg = (await db.execute(stmt_existing_reply)).scalar_one_or_none()
            if winner_msg is not None:
                yield {
                    "event": "completed",
                    "data": {
                        "assistant_message_id": str(winner_msg.id),
                        "content": winner_msg.content,
                        "generation_status": GenerationStatus.completed.value,
                        "is_idempotent_replay": True,
                    },
                }
            else:
                raise
    except asyncio.CancelledError:
        await _quarantine_on_cancel(
            db,
            task_id=task_id,
            attempt_id=attempt_id,
            worker_lease_token=worker_lease_token,
            task_fallback=task,
            attempt_fallback=attempt,
            error_message="Streaming cancelled during Transaction 2 settlement",
        )
        raise
    except Exception as exc:
        logger.exception("Unexpected error during streaming Transaction 2 for task %s", task_id)
        try:
            await db.rollback()
            t_rec = (
                await db.execute(select(GenerationTask).where(GenerationTask.id == task_id).with_for_update())
            ).scalar_one_or_none() or task
            a_rec = (
                await db.execute(
                    select(GenerationTaskAttempt).where(GenerationTaskAttempt.id == attempt_id).with_for_update()
                )
            ).scalar_one_or_none() or attempt
            t_rec.status = GenerationTaskStatus.reconciliation_needed
            t_rec.last_error = f"Streaming Transaction 2 failed: {exc}"
            a_rec.provider = resolved_provider_name
            if llm_response is not None:
                a_rec.status = GenerationAttemptStatus.completed
                a_rec.completed_at = current_time
                a_rec.response_content = llm_response.content
                a_rec.prompt_tokens = getattr(llm_response.usage, "prompt_tokens", 0)
                a_rec.completion_tokens = getattr(llm_response.usage, "completion_tokens", 0)
                a_rec.cost_micros = actual_cost_micros
                a_rec.latency_ms = max(0, getattr(llm_response, "latency_ms", 0))
                a_rec.provider_request_id = getattr(llm_response, "request_id", None)
            else:
                a_rec.status = GenerationAttemptStatus.ambiguous
            a_rec.error_type = type(exc).__name__
            a_rec.error_message = str(exc)
            await db.commit()
        except Exception:
            logger.error("Failed to persist streaming reconciliation quarantine for task %s", task_id)
            raise
        yield _error_event(OrchestratorErrorCode.SETTLEMENT_FAILED)
