"""Durable AI generation orchestration service coordinating tasks, leases, attempts, and accounting.

Guarantees & Architecture:
1. Two-Phase Transaction Boundaries:
   - Transaction 1: Pre-inference quota reservation, attempt allocation ('claimed'), and
     durable provider dispatch commitment ('dispatched') are COMMITTED before any provider I/O.
   - Zero Database Locks Across Network I/O: The provider call runs outside any open DB transaction.
   - Transaction 2: Post-inference worker fencing verification, usage settlement against the
     active reservation, reply persistence with client_message_id idempotency, and terminal state transitions.
2. Worker Fencing:
   - Every attempt records the worker's unique lease_token.
   - If a lease expires and another worker acquires the task, the stale worker is fenced
     upon return (status -> 'stale_received') and cannot settle usage or persist messages.
3. Ambiguity Quarantine:
   - Once a dispatched attempt is committed, timeouts, network drops, or worker crashes
     quarantine the task to 'reconciliation_needed' and attempt to 'ambiguous'.
   - The usage reservation remains active; in-flight provider liabilities are never silently released.
4. Pre-Dispatch Safe Release:
   - If failure occurs before dispatch commitment, the attempt is marked 'failed' and the
     reservation is cleanly returned to the billing period via release_reservation.
5. Idempotent Reply Retrieval:
   - If a visitor message was already answered, returns the existing assistant message
     immediately without re-invoking the provider or creating duplicate charges.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import enum
import logging
from typing import TYPE_CHECKING, Any
import uuid

import httpx
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.security.byok_encryption import KeyEncryptionKeyProvider
from app.models.billing import (
    LLMUsageLog,
    OrganizationBillingPeriod,
    ReservationStatus,
    UsageReservation,
)
from app.models.chatbot import Chatbot, ChatbotStatus
from app.models.conversation import Message, MessageSenderType
from app.models.generation import GenerationTask, GenerationTaskStatus
from app.models.generation_attempt import GenerationAttemptStatus, GenerationTaskAttempt
from app.schemas.conversation import GenerationStatus
from app.services.billing.accounting import (
    AccountingErrorCode,
    release_reservation,
    reserve_usage,
    settle_reservation,
)
if TYPE_CHECKING:
    from app.services.billing.credit_conversion import CreditRateSchedule
    from app.services.billing.credit_coordinator import (
        BYOKNoDebitResult,
        CreditCoordinator,
    )
    from app.services.billing.credit_ledger.contract import VerifiedTenantContext
    from app.services.llm.managed_turn import ManagedTurnOutcome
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
    LLMError,
    LLMProviderError,
    LLMResponse,
    LLMTimeoutError,
)
from app.services.llm.entitlements import (
    BYOKProviderConfig,
    EntitlementBlockReason,
    InferenceEntitlementMode,
    ManagedGeminiConfig,
    OrganizationEntitlement,
    TrialCreditStatus,
    resolve_organization_llm_entitlement,
    resolve_provider_for_entitlement,
)
from app.services.llm.provider_factory import resolve_authorized_llm_provider
from app.services.llm.runtime_resolver import resolve_chatbot_authorized_provider
from app.services.llm.context import (
    PROVIDER_OVERHEAD_SAFETY_MARGIN_TOKENS,
    ContextBudgetExceededError,
    apply_input_token_budget,
    build_conversation_context,
    validate_minimum_input_budget,
)
from app.services.llm.service import get_llm_provider

logger = logging.getLogger(__name__)


def _resolve_provider_name(provider: BaseLLMProvider | None) -> str:
    """Resolve the explicit provider identifier from the provider instance or config."""
    if provider is not None:
        raw_name = getattr(provider, "provider_name", None)
        if isinstance(raw_name, str) and raw_name.strip() and raw_name.strip().lower() != "unknown":
            return raw_name.strip().lower()
    configured = settings.llm_provider.strip().lower()
    return configured or "unknown"


def _sanitize_pre_dispatch_error(exc: Exception) -> str:
    """Return a safe, prompt-free diagnostic summary for pre-dispatch context errors."""
    if isinstance(exc, ContextBudgetExceededError):
        return "Context budget exceeded"
    return f"Pre-dispatch context error ({type(exc).__name__})"


async def _quarantine_on_cancel(
    db: AsyncSession,
    *,
    task_id: uuid.UUID,
    attempt_id: uuid.UUID,
    worker_lease_token: uuid.UUID,
    task_fallback: GenerationTask,
    attempt_fallback: GenerationTaskAttempt,
    error_message: str,
) -> None:
    """Persist fenced ambiguity quarantine when an in-flight turn is cancelled.

    Runs inside a bounded asyncio.shield() so the outer cancellation does not abort
    the quarantine commit. Clears any pending/aborted transaction on `db`, and falls
    back to a fresh AsyncSession on `db.bind` if `db` itself is unusable.
    """

    async def _apply_quarantine(session: AsyncSession) -> None:
        res_t = await session.execute(
            select(GenerationTask).where(GenerationTask.id == task_id).with_for_update()
        )
        t_rec = res_t.scalar_one_or_none() or task_fallback
        res_a = await session.execute(
            select(GenerationTaskAttempt).where(GenerationTaskAttempt.id == attempt_id).with_for_update()
        )
        a_rec = res_a.scalar_one_or_none() or attempt_fallback

        if t_rec.lease_token != worker_lease_token:
            a_rec.status = GenerationAttemptStatus.stale_received
            a_rec.error_type = "CancelledError"
            a_rec.error_message = "Worker lease expired before cancellation quarantine"
        else:
            a_rec.status = GenerationAttemptStatus.ambiguous
            a_rec.error_type = "CancelledError"
            a_rec.error_message = error_message
            t_rec.status = GenerationTaskStatus.reconciliation_needed
            t_rec.last_error = error_message
        await session.commit()

    async def _run_shielded() -> None:
        try:
            await db.rollback()
        except Exception:
            pass
        try:
            await _apply_quarantine(db)
            return
        except Exception as primary_exc:
            logger.warning(
                "Primary session quarantine failed on cancellation for task %s (%s); trying fresh session",
                task_id,
                type(primary_exc).__name__,
            )
        bind = getattr(db, "bind", None)
        if bind is not None:
            try:
                async with AsyncSession(bind=bind, expire_on_commit=False) as recovery_db:
                    await _apply_quarantine(recovery_db)
            except Exception as fallback_exc:
                logger.error(
                    "Fallback session quarantine failed on cancellation for task %s (%s)",
                    task_id,
                    type(fallback_exc).__name__,
                )

    try:
        await asyncio.wait_for(_run_shielded(), timeout=5.0)
    except BaseException as cancel_exc:
        if not isinstance(cancel_exc, asyncio.CancelledError):
            logger.error(
                "Cancellation quarantine did not complete cleanly for task %s (%s)",
                task_id,
                type(cancel_exc).__name__,
            )


class OrchestratorErrorCode(str, enum.Enum):
    """Categorized outcome codes for durable generation orchestration."""

    QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"
    SPENDING_CAP_EXHAUSTED = "SPENDING_CAP_EXHAUSTED"
    NO_ACTIVE_BILLING_PERIOD = "NO_ACTIVE_BILLING_PERIOD"
    TASK_ALREADY_COMPLETED = "TASK_ALREADY_COMPLETED"
    TASK_IN_PROGRESS = "TASK_IN_PROGRESS"
    TASK_QUARANTINED = "TASK_QUARANTINED"
    MAX_ATTEMPTS_EXCEEDED = "MAX_ATTEMPTS_EXCEEDED"
    PRE_DISPATCH_FAILURE = "PRE_DISPATCH_FAILURE"
    PROVIDER_TIMEOUT = "PROVIDER_TIMEOUT"
    PROVIDER_ERROR = "PROVIDER_ERROR"
    STALE_LEASE_FENCED = "STALE_LEASE_FENCED"
    SETTLEMENT_FAILED = "SETTLEMENT_FAILED"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    INVALID_OWNERSHIP = "INVALID_OWNERSHIP"
    CONTEXT_BUDGET_EXCEEDED = "CONTEXT_BUDGET_EXCEEDED"
    SUBSCRIPTION_INACTIVE = "SUBSCRIPTION_INACTIVE"
    GRACE_PERIOD_EXPIRED = "GRACE_PERIOD_EXPIRED"
    SUBSCRIPTION_NOT_FOUND = "SUBSCRIPTION_NOT_FOUND"
    PROVIDER_ENTITLEMENT_BLOCKED = "PROVIDER_ENTITLEMENT_BLOCKED"
    BYOK_NOT_CONFIGURED = "BYOK_NOT_CONFIGURED"
    TRIAL_EXPIRED = "TRIAL_EXPIRED"
    TRIAL_CREDITS_EXHAUSTED = "TRIAL_CREDITS_EXHAUSTED"
    MANAGED_GEMINI_NOT_CONFIGURED = "MANAGED_GEMINI_NOT_CONFIGURED"
    MANAGED_CREDITS_EXHAUSTED = "MANAGED_CREDITS_EXHAUSTED"
    SESSION_LIMIT_REACHED = "SESSION_LIMIT_REACHED"


@dataclass(frozen=True)
class OrchestrationResult:
    """Detailed typed outcome of an orchestrated generation turn."""

    status: GenerationStatus
    reply_message: Message | None = None
    task: GenerationTask | None = None
    attempt: GenerationTaskAttempt | None = None
    usage_log: LLMUsageLog | None = None
    tokens_used: int = 0
    cost_micros: int = 0
    error_code: OrchestratorErrorCode | None = None
    error_message: str | None = None
    is_idempotent_replay: bool = False
    byok_accounting: BYOKNoDebitResult | None = None
    managed_turn_outcome: ManagedTurnOutcome | None = None


def _map_entitlement_block_to_error_code(
    reason: EntitlementBlockReason | None,
) -> OrchestratorErrorCode:
    if reason == EntitlementBlockReason.NO_ACTIVE_BILLING_PERIOD:
        return OrchestratorErrorCode.NO_ACTIVE_BILLING_PERIOD
    if reason == EntitlementBlockReason.SUBSCRIPTION_INACTIVE:
        return OrchestratorErrorCode.SUBSCRIPTION_INACTIVE
    if reason == EntitlementBlockReason.GRACE_PERIOD_EXPIRED:
        return OrchestratorErrorCode.GRACE_PERIOD_EXPIRED
    if reason == EntitlementBlockReason.SUBSCRIPTION_NOT_FOUND:
        return OrchestratorErrorCode.SUBSCRIPTION_NOT_FOUND
    if reason == EntitlementBlockReason.BYOK_PROVIDER_NOT_CONFIGURED:
        return OrchestratorErrorCode.BYOK_NOT_CONFIGURED
    if reason == EntitlementBlockReason.TRIAL_EXPIRED:
        return OrchestratorErrorCode.TRIAL_EXPIRED
    if reason == EntitlementBlockReason.TRIAL_CREDITS_EXHAUSTED:
        return OrchestratorErrorCode.TRIAL_CREDITS_EXHAUSTED
    if reason == EntitlementBlockReason.MANAGED_GEMINI_NOT_CONFIGURED:
        return OrchestratorErrorCode.MANAGED_GEMINI_NOT_CONFIGURED
    if reason == EntitlementBlockReason.MANAGED_CREDITS_EXHAUSTED:
        return OrchestratorErrorCode.MANAGED_CREDITS_EXHAUSTED
    return OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED


async def orchestrate_assistant_reply(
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
) -> OrchestrationResult:
    """Coordinate reliable, durable, and fenced AI generation and settlement.

    Args:
        db: Active SQLAlchemy async session.
        chatbot: Chatbot associated with the conversation.
        conversation_id: Active conversation identifier.
        visitor_message: The visitor message requesting an assistant reply.
        pricing: Model pricing configuration (defaults to mock model pricing).
        provider: Provider instance (defaults to configured mock provider).
        lease_duration_seconds: Worker lease duration before failover is permitted.
        max_task_attempts: Maximum provider execution attempts per task.
        now: Optional datetime override for deterministic testing.

    Returns:
        OrchestrationResult: Complete outcome details.
    """
    current_time = now or datetime.now(timezone.utc)
    correlation_key = f"reply:{visitor_message.id}"

    # -------------------------------------------------------------------------
    # PHASE 0: Unconditional Production Boundary (runs BEFORE any DB lookup or replay)
    # -------------------------------------------------------------------------
    is_prod_env = (getattr(settings, "environment", "") or "").strip().lower() == "production"
    if is_prod_env and provider is not None:
        return OrchestrationResult(
            status=GenerationStatus.failed,
            error_code=OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED,
            error_message="Direct provider injection is not permitted in production.",
        )

    if is_prod_env:
        bot_org_id = getattr(chatbot, "organization_id", None) if chatbot is not None else None
        if not isinstance(bot_org_id, uuid.UUID):
            return OrchestrationResult(
                status=GenerationStatus.failed,
                error_code=OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED,
                error_message="Persisted chatbot organization context is missing or invalid.",
            )
        if not isinstance(expected_tenant_org_id, uuid.UUID):
            return OrchestrationResult(
                status=GenerationStatus.failed,
                error_code=OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED,
                error_message="Trusted tenant organization context is required in production.",
            )
        if expected_tenant_org_id != bot_org_id:
            return OrchestrationResult(
                status=GenerationStatus.failed,
                error_code=OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED,
                error_message="Tenant organization context does not match persisted chatbot ownership.",
            )

    # -------------------------------------------------------------------------
    # PHASE 1: Idempotency & Task Acquisition (Transaction 1)
    # -------------------------------------------------------------------------

    # 1. Preliminary Check: Has this visitor message already been answered?
    stmt_existing_reply = select(Message).where(
        Message.conversation_id == conversation_id,
        Message.client_message_id == correlation_key,
    )
    existing_reply = (await db.execute(stmt_existing_reply)).scalar_one_or_none()
    if existing_reply is not None:
        # Load task if available
        stmt_task = select(GenerationTask).where(
            GenerationTask.visitor_message_id == visitor_message.id
        )
        task = (await db.execute(stmt_task)).scalar_one_or_none()
        return OrchestrationResult(
            status=GenerationStatus.completed,
            reply_message=existing_reply,
            task=task,
            is_idempotent_replay=True,
        )

    # 2. Provider Disabled Safeguard
    if settings.llm_provider.strip().lower() == "disabled":
        return OrchestrationResult(
            status=GenerationStatus.skipped,
            reply_message=None,
        )

    # 3. Resolve Active Billing Period for Tenant
    stmt_bp = select(OrganizationBillingPeriod).where(
        OrganizationBillingPeriod.organization_id == chatbot.organization_id,
        OrganizationBillingPeriod.is_active == True,
    )
    res_bp = await db.execute(stmt_bp)
    billing_period = res_bp.scalar_one_or_none()
    if billing_period is None:
        return OrchestrationResult(
            status=GenerationStatus.failed,
            error_code=OrchestratorErrorCode.NO_ACTIVE_BILLING_PERIOD,
            error_message="No active billing period found for organization",
        )

    # 3b. Organization-Scoped Provider Entitlement Gate (resolved BEFORE pricing!)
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
            effective_tenant_org_id = expected_tenant_org_id
            if not isinstance(effective_tenant_org_id, uuid.UUID):
                return OrchestrationResult(
                    status=GenerationStatus.failed,
                    error_code=OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED,
                    error_message="Trusted tenant organization context is required for managed runtime resolution.",
                )
            if effective_tenant_org_id != chatbot.organization_id:
                return OrchestrationResult(
                    status=GenerationStatus.failed,
                    error_code=OrchestratorErrorCode.INVALID_OWNERSHIP,
                    error_message="Tenant organization context does not match persisted chatbot ownership.",
                )
            try:
                entitlement, resolved_entitled_provider = await resolve_chatbot_authorized_provider(
                    db,
                    chatbot_id=chatbot.id,
                    expected_tenant_org_id=effective_tenant_org_id,
                    billing_period=billing_period,
                    trial_credit_status=trial_credit_status,
                    managed_gemini_api_key=managed_gemini_api_key,
                    kek_provider=kek_provider,
                    transport=transport,
                    now=current_time,
                )
            except LLMConfigurationError as cfg_exc:
                return OrchestrationResult(
                    status=GenerationStatus.failed,
                    error_code=OrchestratorErrorCode.MANAGED_GEMINI_NOT_CONFIGURED,
                    error_message=str(cfg_exc),
                )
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
                return OrchestrationResult(
                    status=GenerationStatus.failed,
                    error_code=_map_entitlement_block_to_error_code(entitlement.block_reason),
                    error_message=entitlement.message,
                )
            if provider is not None:
                injected_name = _resolve_provider_name(provider)
                if injected_name not in entitlement.permitted_providers:
                    return OrchestrationResult(
                        status=GenerationStatus.failed,
                        error_code=OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED,
                        error_message=(
                            f"Provider '{injected_name}' is not permitted for organization entitlement "
                            f"mode '{entitlement.mode.value}'."
                        ),
                    )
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
                except LLMConfigurationError as cfg_exc:
                    err_code = (
                        OrchestratorErrorCode.BYOK_NOT_CONFIGURED
                        if entitlement.mode == InferenceEntitlementMode.PAID_BYOK
                        else OrchestratorErrorCode.PRE_DISPATCH_FAILURE
                    )
                    return OrchestrationResult(
                        status=GenerationStatus.failed,
                        error_code=err_code,
                        error_message=str(cfg_exc),
                    )

        if entitlement.mode == InferenceEntitlementMode.PAID_BYOK:
            from app.services.llm.managed_turn import execute_byok_accounting_bypass

            byok_accounting_result = execute_byok_accounting_bypass(entitlement)
        elif entitlement.mode == InferenceEntitlementMode.PAID_MANAGED_GEMINI:
            if not credit_ledger_on:
                return OrchestrationResult(
                    status=GenerationStatus.failed,
                    error_code=OrchestratorErrorCode.MANAGED_GEMINI_NOT_CONFIGURED,
                    error_message="Credit ledger is disabled; managed Gemini inference cannot execute.",
                )
            if credit_coordinator is None:
                return OrchestrationResult(
                    status=GenerationStatus.failed,
                    error_code=OrchestratorErrorCode.MANAGED_GEMINI_NOT_CONFIGURED,
                    error_message="Credit coordinator is not configured for managed Gemini inference.",
                )
            if credit_rate_schedule is None or credit_rate_schedule.is_active is not True:
                return OrchestrationResult(
                    status=GenerationStatus.failed,
                    error_code=OrchestratorErrorCode.MANAGED_GEMINI_NOT_CONFIGURED,
                    error_message="An active approved CreditRateSchedule is required for managed Gemini inference.",
                )
            if (
                isinstance(reservation_micro_credits, bool)
                or not isinstance(reservation_micro_credits, int)
                or reservation_micro_credits <= 0
            ):
                return OrchestrationResult(
                    status=GenerationStatus.failed,
                    error_code=OrchestratorErrorCode.MANAGED_GEMINI_NOT_CONFIGURED,
                    error_message="A positive integer reservation_micro_credits is required for managed Gemini inference.",
                )
            if tenant_context is None or tenant_context.organization_id != chatbot.organization_id:
                return OrchestrationResult(
                    status=GenerationStatus.failed,
                    error_code=OrchestratorErrorCode.INVALID_OWNERSHIP,
                    error_message="Verified tenant context does not match persisted chatbot ownership.",
                )

    # 4. Derive authoritative provider & model identity, then resolve matching pricing
    if resolved_entitled_provider is not None:
        effective_provider_name = _resolve_provider_name(resolved_entitled_provider)
        effective_model_name = (
            getattr(resolved_entitled_provider, "model_name", None)
            or (entitlement.byok_config.model_name if entitlement and entitlement.byok_config else settings.llm_model)
        )
    elif provider is not None:
        effective_provider_name = _resolve_provider_name(provider)
        effective_model_name = getattr(provider, "model_name", None) or settings.llm_model
    elif entitlement is not None and entitlement.mode == InferenceEntitlementMode.PAID_BYOK and entitlement.byok_config is not None:
        effective_provider_name = entitlement.byok_config.provider_name.strip().lower()
        effective_model_name = entitlement.byok_config.model_name.strip()
    else:
        effective_provider_name = settings.llm_provider.strip().lower()
        effective_model_name = settings.llm_model

    is_paid_byok_mode = (
        entitlement is not None and entitlement.mode == InferenceEntitlementMode.PAID_BYOK
    )
    is_paid_managed_gemini_mode = (
        entitlement is not None and entitlement.mode == InferenceEntitlementMode.PAID_MANAGED_GEMINI
    )

    resolved_pricing: ModelPricing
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
        if is_paid_byok_mode:
            if pricing.is_mock or pricing.pricing_version == GROQ_PRICING_VERSION:
                return OrchestrationResult(
                    status=GenerationStatus.failed,
                    error_code=OrchestratorErrorCode.PRE_DISPATCH_FAILURE,
                    error_message=(
                        f"Pricing version '{pricing.pricing_version}' is not valid for paid BYOK "
                        f"provider '{effective_provider_name}'."
                    ),
                )
            if effective_model_name and pricing.model_name != effective_model_name:
                return OrchestrationResult(
                    status=GenerationStatus.failed,
                    error_code=OrchestratorErrorCode.PRE_DISPATCH_FAILURE,
                    error_message=(
                        f"Pricing model '{pricing.model_name}' does not match authorized model "
                        f"'{effective_model_name}'."
                    ),
                )
        resolved_pricing = pricing
    else:
        if is_paid_byok_mode:
            return OrchestrationResult(
                status=GenerationStatus.failed,
                error_code=OrchestratorErrorCode.PRE_DISPATCH_FAILURE,
                error_message=(
                    f"Model pricing not configured for BYOK provider '{effective_provider_name}' "
                    f"and model '{effective_model_name}'."
                ),
            )
        try:
            pricing_version = (
                GROQ_PRICING_VERSION
                if effective_provider_name == "groq"
                else DEV_MOCK_PRICING_VERSION
            )
            resolved_pricing = get_model_pricing(effective_model_name, pricing_version)
        except Exception as exc:
            logger.error(
                "Pricing configuration not found for provider '%s', model '%s': %s. "
                "Register a ModelPricing entry in pricing.py.",
                effective_provider_name,
                effective_model_name,
                exc,
            )
            return OrchestrationResult(
                status=GenerationStatus.failed,
                error_code=OrchestratorErrorCode.PRE_DISPATCH_FAILURE,
                error_message=(
                    f"Model pricing not configured for '{effective_model_name}'. "
                    "Contact support if this error persists."
                ),
            )

    # 4.5. Pre-Reservation Input Budget Check (never silently truncate current visitor message)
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
            logger.warning(
                "Visitor message rejected pre-dispatch: exceeds safe input context budget"
            )
            return OrchestrationResult(
                status=GenerationStatus.failed,
                error_code=OrchestratorErrorCode.CONTEXT_BUDGET_EXCEEDED,
                error_message="Request exceeds the supported context size.",
            )

    # 5. Acquire or Create GenerationTask with Lease Fencing
    worker_lease_token = uuid.uuid4()
    lease_expires = current_time + timedelta(seconds=lease_duration_seconds)

    stmt_task = (
        select(GenerationTask)
        .where(GenerationTask.visitor_message_id == visitor_message.id)
        .with_for_update()
    )
    res_task = await db.execute(stmt_task)
    task = res_task.scalar_one_or_none()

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
            # Concurrent worker created it first: catch conflict and load winner's task
            await db.rollback()
            res_winner = await db.execute(stmt_task)
            task = res_winner.scalar_one_or_none()
            if task is None:
                raise RuntimeError("Failed to resolve concurrently created generation task")

    # If task exists, validate ownership and lease
    if task.organization_id != chatbot.organization_id or task.conversation_id != conversation_id:
        return OrchestrationResult(
            status=GenerationStatus.failed,
            error_code=OrchestratorErrorCode.INVALID_OWNERSHIP,
            error_message="Generation task tenant or conversation mismatch",
        )

    if task.status == GenerationTaskStatus.completed:
        # Task was completed by another worker; retrieve answer
        res_completed_reply = await db.execute(stmt_existing_reply)
        completed_msg = res_completed_reply.scalar_one_or_none()
        return OrchestrationResult(
            status=GenerationStatus.completed,
            reply_message=completed_msg,
            task=task,
            is_idempotent_replay=True,
        )

    if task.status == GenerationTaskStatus.reconciliation_needed:
        return OrchestrationResult(
            status=GenerationStatus.failed,
            task=task,
            error_code=OrchestratorErrorCode.TASK_QUARANTINED,
            error_message="Task is quarantined in reconciliation_needed state; provider retry blocked",
        )

    if task.status != GenerationTaskStatus.pending:
        return OrchestrationResult(
            status=GenerationStatus.failed,
            task=task,
            error_code=OrchestratorErrorCode.TASK_IN_PROGRESS,
            error_message=f"Task is in non-pending state: {task.status.value}",
        )

    # If task already exists and is pending, check lease
    if task.id != getattr(task, "_is_just_created", None) and task.lease_token != worker_lease_token:
        if task.lease_expires_at > current_time:
            # Task actively leased by another live worker
            return OrchestrationResult(
                status=GenerationStatus.failed,
                task=task,
                error_code=OrchestratorErrorCode.TASK_IN_PROGRESS,
                error_message="Task is actively leased by another worker",
            )
        else:
            # Lease expired: before takeover, inspect existing attempts for ambiguous/dispatched states
            stmt_existing_attempts = (
                select(GenerationTaskAttempt)
                .where(GenerationTaskAttempt.generation_task_id == task.id)
                .with_for_update()
            )
            res_existing_attempts = await db.execute(stmt_existing_attempts)
            existing_attempts = res_existing_attempts.scalars().all()

            # MANDATORY INVARIANT: A dispatched attempt cannot become retryable merely
            # because its worker lease expired. The provider request may have been processed.
            # It is ambiguous and MUST be quarantined!
            in_flight_dispatched = next(
                (a for a in existing_attempts if a.status == GenerationAttemptStatus.dispatched),
                None,
            )
            if in_flight_dispatched is not None:
                logger.warning(
                    "Task %s has dispatched attempt %s with expired lease; quarantining to reconciliation_needed",
                    task.id,
                    in_flight_dispatched.attempt_number,
                )
                in_flight_dispatched.status = GenerationAttemptStatus.ambiguous
                in_flight_dispatched.error_message = (
                    "Worker lease expired while attempt was in dispatched state"
                )
                task.status = GenerationTaskStatus.reconciliation_needed
                task.last_error = (
                    f"Attempt {in_flight_dispatched.attempt_number} was dispatched "
                    "but worker lease expired without recorded outcome"
                )
                await db.commit()
                return OrchestrationResult(
                    status=GenerationStatus.failed,
                    task=task,
                    attempt=in_flight_dispatched,
                    error_code=OrchestratorErrorCode.TASK_QUARANTINED,
                    error_message="Task quarantined: previous worker lease expired during provider dispatch",
                )

            # Check for existing ambiguous attempt
            ambiguous_attempt = next(
                (a for a in existing_attempts if a.status == GenerationAttemptStatus.ambiguous),
                None,
            )
            if ambiguous_attempt is not None:
                task.status = GenerationTaskStatus.reconciliation_needed
                task.last_error = (
                    f"Task quarantined due to ambiguous attempt {ambiguous_attempt.attempt_number}"
                )
                await db.commit()
                return OrchestrationResult(
                    status=GenerationStatus.failed,
                    task=task,
                    attempt=ambiguous_attempt,
                    error_code=OrchestratorErrorCode.TASK_QUARANTINED,
                    error_message="Task is quarantined in reconciliation_needed state; provider retry blocked",
                )

            # Clean up any abandoned 'claimed' attempts (worker crashed before dispatch was committed)
            for a in existing_attempts:
                if a.status == GenerationAttemptStatus.claimed:
                    a.status = GenerationAttemptStatus.failed
                    a.error_message = "Previous worker crashed before dispatch commitment"

            # Safe to take over expired lease
            task.lease_token = worker_lease_token
            task.lease_version += 1
            task.lease_expires_at = lease_expires
            await db.flush()

    # -------------------------------------------------------------------------
    # PHASE 2: Quota & Turn Cost Reservation
    # (PAID_MANAGED_GEMINI uses CreditCoordinator inside Phase 6 instead of legacy token reservation.)
    # -------------------------------------------------------------------------

    active_reservation: UsageReservation | None = None
    if not is_paid_managed_gemini_mode:
        stmt_res = select(UsageReservation).where(
            UsageReservation.generation_task_id == task.id,
            UsageReservation.status == ReservationStatus.active,
        )
        active_reservation = (await db.execute(stmt_res)).scalar_one_or_none()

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
                return OrchestrationResult(
                    status=GenerationStatus.failed,
                    task=task,
                    error_code=err_code,
                    error_message=reserve_result.message,
                )
            active_reservation = reserve_result.reservation

    # -------------------------------------------------------------------------
    # PHASE 3: Attempt Allocation ('claimed')
    # -------------------------------------------------------------------------

    stmt_max_attempt = select(
        func.coalesce(func.max(GenerationTaskAttempt.attempt_number), 0)
    ).where(GenerationTaskAttempt.generation_task_id == task.id)
    current_max_num = (await db.execute(stmt_max_attempt)).scalar() or 0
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
        return OrchestrationResult(
            status=GenerationStatus.failed,
            task=task,
            error_code=OrchestratorErrorCode.MAX_ATTEMPTS_EXCEEDED,
            error_message=f"Exceeded max attempts ({task.max_attempts})",
        )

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

    # -------------------------------------------------------------------------
    # PHASE 4: Pre-Dispatch Context & Validation
    # -------------------------------------------------------------------------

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
        logger.error("Pre-dispatch context building error (%s)", type(exc).__name__)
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
        return OrchestrationResult(
            status=GenerationStatus.failed,
            task=task,
            attempt=attempt,
            error_code=OrchestratorErrorCode.PRE_DISPATCH_FAILURE,
            error_message=sanitized_error,
        )

    # -------------------------------------------------------------------------
    # PHASE 5: Durable Dispatch Marker & Transaction 1 COMMIT
    # -------------------------------------------------------------------------

    # Fencing assertion: Ensure lease has not expired or mutated before committing dispatch
    if task.lease_token != worker_lease_token or task.lease_expires_at <= current_time:
        attempt.status = GenerationAttemptStatus.failed
        attempt.error_message = "Worker lease expired before provider dispatch commitment"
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
        return OrchestrationResult(
            status=GenerationStatus.failed,
            task=task,
            attempt=attempt,
            error_code=OrchestratorErrorCode.STALE_LEASE_FENCED,
            error_message="Worker lease expired before provider dispatch could be committed",
        )

    if attempt.status != GenerationAttemptStatus.claimed:
        raise RuntimeError(f"Invalid prior attempt state for dispatch: {attempt.status.value}")

    attempt.status = GenerationAttemptStatus.dispatched
    attempt.dispatched_at = current_time
    task_id: uuid.UUID = task.id
    attempt_id: uuid.UUID = attempt.id

    # COMMIT Transaction 1: Dispatch marker is now durably persisted in database.
    # From this point forward, the reservation CANNOT be released without reconciliation.
    await db.commit()

    # -------------------------------------------------------------------------
    # PHASE 6: LLM Provider Invocation (OUTSIDE Database Transaction)
    # -------------------------------------------------------------------------

    # In production, dispatch ONLY the provider resolved from organization entitlements;
    # never fall back to global get_llm_provider() or arbitrary injected instances.
    if is_prod_env:
        if resolved_entitled_provider is None:
            raise LLMConfigurationError(
                "No authorized organization provider resolved for production dispatch."
            )
        active_provider = resolved_entitled_provider
    else:
        active_provider = provider or resolved_entitled_provider or get_llm_provider()
    resolved_provider_name = _resolve_provider_name(active_provider)
    llm_response: LLMResponse | None = None
    provider_error: Exception | None = None
    managed_turn_outcome: ManagedTurnOutcome | None = None

    try:
        if is_paid_managed_gemini_mode:
            from app.services.llm.managed_turn import (
                execute_non_streaming_managed_gemini_turn,
            )

            assert entitlement is not None
            assert credit_coordinator is not None
            assert tenant_context is not None
            assert credit_rate_schedule is not None
            assert reservation_micro_credits is not None
            managed_turn_outcome = await execute_non_streaming_managed_gemini_turn(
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
                db=db,
                system_prompt=bounded_system_prompt,
                temperature=settings.llm_temperature,
                max_tokens=min(settings.llm_max_output_tokens, resolved_pricing.max_output_tokens),
                timeout_seconds=settings.llm_timeout_seconds,
            )
            llm_response = managed_turn_outcome.response
        else:
            llm_response = await active_provider.generate_reply(
                messages=context_messages,
                system_prompt=bounded_system_prompt,
                temperature=settings.llm_temperature,
                max_tokens=min(settings.llm_max_output_tokens, resolved_pricing.max_output_tokens),
                timeout_seconds=settings.llm_timeout_seconds,
            )
    except asyncio.CancelledError:
        logger.warning(
            "Generation cancelled during provider I/O for task %s; quarantining to reconciliation_needed",
            task_id,
        )
        await _quarantine_on_cancel(
            db,
            task_id=task_id,
            attempt_id=attempt_id,
            worker_lease_token=worker_lease_token,
            task_fallback=task,
            attempt_fallback=attempt,
            error_message="Generation cancelled during provider request after dispatch",
        )
        raise
    except Exception as exc:
        provider_error = exc

    # -------------------------------------------------------------------------
    # PHASE 7: Fencing Check & Settlement (Transaction 2)
    # -------------------------------------------------------------------------

    task2 = task
    attempt2 = attempt
    actual_cost_micros = 0

    try:
        # Refresh task and attempt state in Transaction 2
        res_task2 = await db.execute(
            select(GenerationTask).where(GenerationTask.id == task.id).with_for_update()
        )
        task2 = res_task2.scalar_one_or_none() or task

        res_attempt2 = await db.execute(
            select(GenerationTaskAttempt).where(GenerationTaskAttempt.id == attempt.id).with_for_update()
        )
        attempt2 = res_attempt2.scalar_one_or_none() or attempt

        # Fencing Guard: Did another worker take over the lease while we were calling the provider?
        if task2.lease_token != worker_lease_token:
            logger.warning(
                "Worker fence: lease lost for task %s (expected %s, found %s)",
                task2.id,
                worker_lease_token,
                task2.lease_token,
            )
            attempt2.status = GenerationAttemptStatus.stale_received
            attempt2.error_message = "Worker lease expired; fenced from settlement"
            await db.commit()
            return OrchestrationResult(
                status=GenerationStatus.failed,
                task=task2,
                attempt=attempt2,
                error_code=OrchestratorErrorCode.STALE_LEASE_FENCED,
                error_message="Worker was fenced due to expired lease token",
            )

        # Branch M: Managed Gemini Credit-Ledger Turn Outcome
        if is_paid_managed_gemini_mode:
            from app.services.llm.managed_turn import ManagedTurnStatus

            assert managed_turn_outcome is not None
            if managed_turn_outcome.status != ManagedTurnStatus.COMPLETED:
                err_msg = managed_turn_outcome.error_message or "Managed Gemini turn did not complete."
                if managed_turn_outcome.status == ManagedTurnStatus.RECONCILIATION_REQUIRED:
                    attempt2.provider = resolved_provider_name
                    if managed_turn_outcome.response is not None:
                        attempt2.status = GenerationAttemptStatus.completed
                        attempt2.completed_at = current_time
                        attempt2.response_content = managed_turn_outcome.response.content
                        attempt2.latency_ms = max(
                            0, getattr(managed_turn_outcome.response, "latency_ms", 0)
                        )
                        attempt2.provider_request_id = getattr(
                            managed_turn_outcome.response, "request_id", None
                        )
                    else:
                        attempt2.status = GenerationAttemptStatus.ambiguous
                    attempt2.error_message = err_msg
                    task2.status = GenerationTaskStatus.reconciliation_needed
                    task2.last_error = err_msg
                    err_code = (
                        OrchestratorErrorCode.SETTLEMENT_FAILED
                        if managed_turn_outcome.response is not None
                        else OrchestratorErrorCode.TASK_QUARANTINED
                    )
                elif managed_turn_outcome.status == ManagedTurnStatus.INSUFFICIENT_CREDITS:
                    attempt2.status = GenerationAttemptStatus.failed
                    attempt2.error_message = err_msg
                    task2.status = GenerationTaskStatus.failed
                    task2.last_error = err_msg
                    err_code = OrchestratorErrorCode.MANAGED_CREDITS_EXHAUSTED
                elif managed_turn_outcome.status == ManagedTurnStatus.DEFINITE_PRE_DISPATCH_FAILURE:
                    attempt2.status = GenerationAttemptStatus.failed
                    attempt2.error_message = err_msg
                    task2.status = GenerationTaskStatus.failed
                    task2.last_error = err_msg
                    err_code = OrchestratorErrorCode.PROVIDER_ERROR
                else:
                    attempt2.status = GenerationAttemptStatus.failed
                    attempt2.error_message = err_msg
                    task2.status = GenerationTaskStatus.failed
                    task2.last_error = err_msg
                    err_code = OrchestratorErrorCode.MANAGED_GEMINI_NOT_CONFIGURED
                await db.commit()
                return OrchestrationResult(
                    status=GenerationStatus.failed,
                    task=task2,
                    attempt=attempt2,
                    error_code=err_code,
                    error_message=err_msg,
                    managed_turn_outcome=managed_turn_outcome,
                )

            # Managed Gemini COMPLETED and already settled via CreditCoordinator
            assert llm_response is not None
            assert llm_response.usage is not None
            p_tokens = llm_response.usage.prompt_tokens
            cached_p_tokens = llm_response.usage.cached_prompt_tokens
            c5m_p_tokens = llm_response.usage.cache_creation_5m_prompt_tokens
            c1h_p_tokens = llm_response.usage.cache_creation_1h_prompt_tokens
            c_tokens = llm_response.usage.completion_tokens
            total_tokens = p_tokens + c_tokens
            response_latency_ms = max(0, getattr(llm_response, "latency_ms", 0))
            response_request_id = getattr(llm_response, "request_id", None)

            attempt2.status = GenerationAttemptStatus.completed
            attempt2.completed_at = current_time
            attempt2.provider = resolved_provider_name
            attempt2.response_content = llm_response.content
            attempt2.prompt_tokens = p_tokens
            attempt2.cached_prompt_tokens = cached_p_tokens
            attempt2.cache_creation_5m_prompt_tokens = c5m_p_tokens
            attempt2.cache_creation_1h_prompt_tokens = c1h_p_tokens
            attempt2.completion_tokens = c_tokens
            attempt2.cost_micros = 0
            attempt2.latency_ms = response_latency_ms
            attempt2.provider_request_id = response_request_id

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
                return OrchestrationResult(
                    status=GenerationStatus.completed,
                    reply_message=assistant_msg,
                    task=task2,
                    attempt=attempt2,
                    tokens_used=total_tokens,
                    cost_micros=0,
                    managed_turn_outcome=managed_turn_outcome,
                )
            except IntegrityError:
                await db.rollback()
                res_winner_msg = await db.execute(
                    select(Message).where(
                        Message.conversation_id == conversation_id,
                        Message.client_message_id == correlation_key,
                    )
                )
                winner_msg = res_winner_msg.scalar_one_or_none()
                return OrchestrationResult(
                    status=GenerationStatus.completed,
                    reply_message=winner_msg,
                    task=task2,
                    attempt=attempt2,
                    tokens_used=total_tokens,
                    cost_micros=0,
                    is_idempotent_replay=True,
                    managed_turn_outcome=managed_turn_outcome,
                )

        # Branch A: Provider Call Timed Out or Dropped (Ambiguous Outcome)
        if isinstance(provider_error, LLMTimeoutError):
            logger.warning("Provider timed out after dispatch commitment for task %s", task2.id)
            attempt2.status = GenerationAttemptStatus.ambiguous
            attempt2.error_type = "LLMTimeoutError"
            attempt2.error_message = str(provider_error)
            task2.status = GenerationTaskStatus.reconciliation_needed
            task2.last_error = f"Provider request timed out after dispatch: {provider_error}"
            if is_paid_byok_mode:
                from app.services.billing.byok_usage import safe_record_byok_usage

                await safe_record_byok_usage(
                    db,
                    organization_id=chatbot.organization_id,
                    chatbot_id=chatbot.id,
                    conversation_id=conversation_id,
                    request_correlation_id=correlation_key,
                    provider=resolved_provider_name,
                    model_name=effective_model_name,
                    delivery_mode="non_streaming",
                    outcome="timeout_or_cancelled",
                    usage=None,
                    provider_error_class="LLMTimeoutError",
                )
            # Reservation liability is PRESERVED; never released
            await db.commit()
            return OrchestrationResult(
                status=GenerationStatus.failed,
                task=task2,
                attempt=attempt2,
                error_code=OrchestratorErrorCode.PROVIDER_TIMEOUT,
                error_message="The AI assistant timed out while generating a response. Quarantined for reconciliation.",
            )

        # Branch B: General Provider Error
        if provider_error is not None:
            is_definite = (
                isinstance(provider_error, LLMConfigurationError)
                or getattr(provider_error, "is_definite_rejection", False) is True
            )

            if is_definite:
                logger.warning(
                    "Definite provider rejection for task %s; safely releasing reservation: %s",
                    task2.id,
                    provider_error,
                )
                attempt2.status = GenerationAttemptStatus.failed
                attempt2.error_type = type(provider_error).__name__
                attempt2.error_message = str(provider_error)
                task2.status = GenerationTaskStatus.failed
                task2.last_error = str(provider_error)

                # Safe Release: Provider contract guarantees zero billable work occurred
                res_active_res = await db.execute(
                    select(UsageReservation).where(
                        UsageReservation.generation_task_id == task2.id,
                        UsageReservation.status == ReservationStatus.active,
                    )
                )
                current_reservation = res_active_res.scalar_one_or_none()
                if current_reservation is not None:
                    release_res = await release_reservation(
                        db,
                        reservation_id=current_reservation.id,
                        organization_id=chatbot.organization_id,
                        now=current_time,
                    )
                    if not release_res.success:
                        logger.error(
                            "Failed to release reservation after definite rejection for task %s: %s; quarantining",
                            task2.id,
                            release_res.message,
                        )
                        task2.status = GenerationTaskStatus.reconciliation_needed
                        task2.last_error = (
                            f"Definite provider rejection but reservation release failed: {release_res.message}"
                        )
                if is_paid_byok_mode:
                    from app.services.billing.byok_usage import safe_record_byok_usage

                    await safe_record_byok_usage(
                        db,
                        organization_id=chatbot.organization_id,
                        chatbot_id=chatbot.id,
                        conversation_id=conversation_id,
                        request_correlation_id=correlation_key,
                        provider=resolved_provider_name,
                        model_name=effective_model_name,
                        delivery_mode="non_streaming",
                        outcome="pre_dispatch_failure",
                        usage=None,
                        provider_error_class=type(provider_error).__name__,
                    )
                await db.commit()
                return OrchestrationResult(
                    status=GenerationStatus.failed,
                    task=task2,
                    attempt=attempt2,
                    error_code=OrchestratorErrorCode.PROVIDER_ERROR,
                    error_message="The AI assistant is temporarily unavailable. Your message was saved.",
                )
            else:
                # Uncertain liability: In-flight execution or token billing cannot be ruled out.
                # Retain reservation and quarantine task/attempt to reconciliation_needed/ambiguous.
                logger.warning(
                    "Uncertain provider failure for task %s after dispatch; quarantining to reconciliation_needed: %s",
                    task2.id,
                    provider_error,
                )
                attempt2.status = GenerationAttemptStatus.ambiguous
                attempt2.error_type = type(provider_error).__name__
                attempt2.error_message = str(provider_error)
                task2.status = GenerationTaskStatus.reconciliation_needed
                task2.last_error = f"Provider failure with uncertain liability: {provider_error}"
                if is_paid_byok_mode:
                    from app.services.billing.byok_usage import safe_record_byok_usage

                    await safe_record_byok_usage(
                        db,
                        organization_id=chatbot.organization_id,
                        chatbot_id=chatbot.id,
                        conversation_id=conversation_id,
                        request_correlation_id=correlation_key,
                        provider=resolved_provider_name,
                        model_name=effective_model_name,
                        delivery_mode="non_streaming",
                        outcome="provider_failure",
                        usage=None,
                        provider_error_class=type(provider_error).__name__,
                    )
                # Reservation liability is retained; never released without reconciliation
                await db.commit()
                return OrchestrationResult(
                    status=GenerationStatus.failed,
                    task=task2,
                    attempt=attempt2,
                    error_code=OrchestratorErrorCode.TASK_QUARANTINED,
                    error_message="The AI assistant encountered an uncertain provider failure. Quarantined for reconciliation.",
                )

        # Branch C: Successful Provider Output -> Settlement & Message Persistence
        assert llm_response is not None

        p_tokens = llm_response.usage.prompt_tokens
        cached_p_tokens = llm_response.usage.cached_prompt_tokens
        c5m_p_tokens = llm_response.usage.cache_creation_5m_prompt_tokens
        c1h_p_tokens = llm_response.usage.cache_creation_1h_prompt_tokens
        c_tokens = llm_response.usage.completion_tokens
        total_tokens = p_tokens + c_tokens

        cost_estimate = calculate_turn_cost(
            pricing=resolved_pricing,
            prompt_tokens=p_tokens,
            completion_tokens=c_tokens,
            cached_prompt_tokens=cached_p_tokens,
            cache_creation_5m_prompt_tokens=c5m_p_tokens,
            cache_creation_1h_prompt_tokens=c1h_p_tokens,
        )
        actual_cost_micros = cost_estimate.total_cost_micros

        # Re-verify active reservation
        res_active_res = await db.execute(
            select(UsageReservation).where(
                UsageReservation.generation_task_id == task2.id,
                UsageReservation.status == ReservationStatus.active,
            )
        )
        current_reservation = res_active_res.scalar_one_or_none()
        if current_reservation is None:
            task2.status = GenerationTaskStatus.reconciliation_needed
            task2.last_error = "Active usage reservation missing at post-inference settlement"
            await db.commit()
            return OrchestrationResult(
                status=GenerationStatus.failed,
                task=task2,
                attempt=attempt2,
                error_code=OrchestratorErrorCode.SETTLEMENT_FAILED,
                error_message="Active reservation missing at settlement time",
            )

        response_latency_ms = max(0, getattr(llm_response, "latency_ms", 0))
        response_request_id = getattr(llm_response, "request_id", None)
        response_model = getattr(llm_response, "model", None) or resolved_pricing.model_name

        # Settle Reservation
        settle_result = await settle_reservation(
            db,
            reservation_id=current_reservation.id,
            organization_id=chatbot.organization_id,
            actual_tokens=total_tokens,
            actual_cost_micros=actual_cost_micros,
            prompt_tokens=p_tokens,
            cached_prompt_tokens=cached_p_tokens,
            cache_creation_5m_prompt_tokens=c5m_p_tokens,
            cache_creation_1h_prompt_tokens=c1h_p_tokens,
            completion_tokens=c_tokens,
            pricing=resolved_pricing,
            provider=resolved_provider_name,
            model=response_model,
            pricing_version=resolved_pricing.pricing_version,
            latency_ms=response_latency_ms,
            now=current_time,
        )

        if not settle_result.success:
            # MANDATORY INVARIANT: If settlement fails after provider success, preserve liability
            # and route task to reconciliation_needed; never repeat provider call!
            logger.error("Post-inference settlement failed for task %s: %s", task2.id, settle_result.message)
            attempt2.status = GenerationAttemptStatus.completed
            attempt2.completed_at = current_time
            attempt2.response_content = llm_response.content
            attempt2.prompt_tokens = p_tokens
            attempt2.cached_prompt_tokens = cached_p_tokens
            attempt2.cache_creation_5m_prompt_tokens = c5m_p_tokens
            attempt2.cache_creation_1h_prompt_tokens = c1h_p_tokens
            attempt2.completion_tokens = c_tokens
            attempt2.cost_micros = actual_cost_micros
            attempt2.latency_ms = response_latency_ms
            attempt2.provider_request_id = response_request_id
            attempt2.provider = resolved_provider_name
            task2.status = GenerationTaskStatus.reconciliation_needed
            task2.last_error = f"Settlement failed after provider output: {settle_result.message}"
            await db.commit()
            return OrchestrationResult(
                status=GenerationStatus.failed,
                task=task2,
                attempt=attempt2,
                error_code=OrchestratorErrorCode.SETTLEMENT_FAILED,
                error_message=f"Post-inference settlement failed: {settle_result.message}",
            )

        # Update attempt state to completed
        attempt2.status = GenerationAttemptStatus.completed
        attempt2.completed_at = current_time
        attempt2.provider = resolved_provider_name
        attempt2.response_content = llm_response.content
        attempt2.prompt_tokens = p_tokens
        attempt2.cached_prompt_tokens = cached_p_tokens
        attempt2.cache_creation_5m_prompt_tokens = c5m_p_tokens
        attempt2.cache_creation_1h_prompt_tokens = c1h_p_tokens
        attempt2.completion_tokens = c_tokens
        attempt2.cost_micros = actual_cost_micros
        attempt2.latency_ms = response_latency_ms
        attempt2.provider_request_id = response_request_id

        # Persist Assistant Reply Message
        assistant_msg = Message(
            id=uuid.uuid4(),
            conversation_id=conversation_id,
            sender_type=MessageSenderType.assistant,
            content=llm_response.content,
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
                model_name=response_model,
                delivery_mode="non_streaming",
                outcome="completed",
                usage=llm_response.usage,
            )
            if byok_persist_err is not None:
                logger.warning(
                    "BYOK usage persistence failed after completed inference for task %s: %s",
                    task2.id,
                    type(byok_persist_err).__name__,
                )

        task2.status = GenerationTaskStatus.completed

        try:
            await db.commit()
            await db.refresh(assistant_msg)
            return OrchestrationResult(
                status=GenerationStatus.completed,
                reply_message=assistant_msg,
                task=task2,
                attempt=attempt2,
                usage_log=settle_result.usage_log,
                tokens_used=total_tokens,
                cost_micros=actual_cost_micros,
                byok_accounting=byok_accounting_result,
            )
        except IntegrityError:
            # Concurrent winner inserted client_message_id first
            await db.rollback()
            res_winner_msg = await db.execute(
                select(Message).where(
                    Message.conversation_id == conversation_id,
                    Message.client_message_id == correlation_key,
                )
            )
            winner_msg = res_winner_msg.scalar_one_or_none()
            return OrchestrationResult(
                status=GenerationStatus.completed,
                reply_message=winner_msg,
                task=task2,
                attempt=attempt2,
                usage_log=settle_result.usage_log,
                tokens_used=total_tokens,
                cost_micros=actual_cost_micros,
                is_idempotent_replay=True,
                byok_accounting=byok_accounting_result,
            )
    except asyncio.CancelledError:
        logger.warning(
            "Generation cancelled during Transaction 2 for task %s; quarantining to reconciliation_needed",
            task_id,
        )
        await _quarantine_on_cancel(
            db,
            task_id=task_id,
            attempt_id=attempt_id,
            worker_lease_token=worker_lease_token,
            task_fallback=task,
            attempt_fallback=attempt,
            error_message="Generation cancelled during Transaction 2 settlement",
        )
        raise
    except Exception as exc:
        # Unexpected failure during Transaction 2 settlement / message persistence.
        # Clear aborted transaction via rollback, then in a clean transaction
        # mark task as reconciliation_needed and commit so liability is preserved!
        logger.exception("Unexpected error in Transaction 2 for task %s: %s", task_id, exc)
        try:
            await db.rollback()
            res_t_rec = await db.execute(
                select(GenerationTask).where(GenerationTask.id == task_id).with_for_update()
            )
            t_rec = res_t_rec.scalar_one_or_none() or task
            res_a_rec = await db.execute(
                select(GenerationTaskAttempt).where(GenerationTaskAttempt.id == attempt_id).with_for_update()
            )
            a_rec = res_a_rec.scalar_one_or_none() or attempt

            t_rec.status = GenerationTaskStatus.reconciliation_needed
            t_rec.last_error = f"Transaction 2 failed after provider dispatch: {exc}"
            a_rec.provider = resolved_provider_name
            if llm_response is not None:
                a_rec.status = GenerationAttemptStatus.completed
                a_rec.completed_at = current_time
                a_rec.response_content = llm_response.content
                a_rec.prompt_tokens = getattr(llm_response.usage, "prompt_tokens", 0)
                a_rec.cached_prompt_tokens = getattr(llm_response.usage, "cached_prompt_tokens", 0)
                a_rec.cache_creation_5m_prompt_tokens = getattr(
                    llm_response.usage, "cache_creation_5m_prompt_tokens", 0
                )
                a_rec.cache_creation_1h_prompt_tokens = getattr(
                    llm_response.usage, "cache_creation_1h_prompt_tokens", 0
                )
                a_rec.completion_tokens = getattr(llm_response.usage, "completion_tokens", 0)
                a_rec.cost_micros = actual_cost_micros
                a_rec.latency_ms = max(0, getattr(llm_response, "latency_ms", 0))
                a_rec.provider_request_id = getattr(llm_response, "request_id", None)
            else:
                a_rec.status = GenerationAttemptStatus.ambiguous
            a_rec.error_type = type(exc).__name__
            a_rec.error_message = str(exc)
            await db.commit()
            return OrchestrationResult(
                status=GenerationStatus.failed,
                task=t_rec,
                attempt=a_rec,
                error_code=OrchestratorErrorCode.SETTLEMENT_FAILED,
                error_message=f"Transaction 2 failed: {exc}",
            )
        except Exception as recovery_exc:
            logger.error("Failed to commit reconciliation quarantine for task %s: %s", task.id, recovery_exc)
            raise
