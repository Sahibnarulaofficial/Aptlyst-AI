"""Non-streaming managed-Gemini & BYOK turn coordination helper (Stage F.4.5.1).

Connects:
- `OrganizationEntitlement` (`PAID_MANAGED_GEMINI` / `PAID_BYOK` / `TRIAL_GROQ`)
- `CreditCoordinator` (`reserve_for_turn`, `settle_turn`, `release_on_definite_failure`,
  `quarantine_uncertain_outcome`)
- `BaseLLMProvider.generate_reply(...)` executed strictly outside DB locks/transactions.

Does NOT implement streaming/SSE (Stage F.4.6), activate production pricing,
or hardcode any production Gemini model ID.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import contextlib
from dataclasses import dataclass
import enum
from typing import Literal
import uuid

from app.services.billing.credit_conversion import CreditRateSchedule
from app.services.billing.credit_coordinator import (
    BYOKNoDebitResult,
    CreditCoordinator,
    CreditCoordinatorError,
    CreditReconciliationResult,
    CreditReleaseResult,
    CreditReservationHandle,
    CreditSettlementResult,
    InsufficientCreditsError,
    byok_no_debit_result,
)
from app.services.billing.credit_ledger.contract import VerifiedTenantContext
from app.services.llm.base import (
    BaseLLMProvider,
    LLMConfigurationError,
    LLMMessage,
    LLMProviderError,
    LLMResponse,
    LLMStreamEvent,
    LLMTimeoutError,
)
from app.services.llm.entitlements import (
    InferenceEntitlementMode,
    OrganizationEntitlement,
)


class ManagedTurnStatus(str, enum.Enum):
    COMPLETED = "completed"
    DEFINITE_PRE_DISPATCH_FAILURE = "definite_failure"
    INSUFFICIENT_CREDITS = "insufficient_credits"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class ManagedTurnOutcome:
    status: ManagedTurnStatus
    response: LLMResponse | None = None
    reservation: CreditReservationHandle | None = None
    settlement: CreditSettlementResult | None = None
    release: CreditReleaseResult | None = None
    reconciliation: CreditReconciliationResult | None = None
    error_message: str | None = None


def execute_byok_accounting_bypass(entitlement: OrganizationEntitlement) -> BYOKNoDebitResult:
    """Confirm BYOK mode performs zero Aptlyst Credit deductions."""
    if entitlement.mode != InferenceEntitlementMode.PAID_BYOK:
        raise LLMConfigurationError("BYOK accounting bypass requires PAID_BYOK entitlement.")
    return byok_no_debit_result()


async def execute_non_streaming_managed_gemini_turn(
    *,
    entitlement: OrganizationEntitlement,
    provider: BaseLLMProvider,
    coordinator: CreditCoordinator,
    tenant: VerifiedTenantContext,
    billing_period_id: uuid.UUID,
    generation_task_id: uuid.UUID,
    attempt_number: int,
    schedule: CreditRateSchedule,
    reservation_micro_credits: int,
    messages: list[LLMMessage],
    system_prompt: str | None = None,
    temperature: float = 0.7,
    max_tokens: int = 1000,
    timeout_seconds: float = 10.0,
    db: object | None = None,
    environment: str | None = None,
) -> ManagedTurnOutcome:
    """Execute one non-streaming managed-Gemini turn with full credit lifecycle safety."""
    if not entitlement.is_allowed or entitlement.mode != InferenceEntitlementMode.PAID_MANAGED_GEMINI:
        return ManagedTurnOutcome(
            status=ManagedTurnStatus.BLOCKED,
            error_message="Managed Gemini entitlement is required.",
        )
    if tenant.organization_id != entitlement.organization_id:
        return ManagedTurnOutcome(
            status=ManagedTurnStatus.BLOCKED,
            error_message="Tenant organization context does not match entitlement.",
        )
    if getattr(provider, "provider_name", None) != "gemini":
        return ManagedTurnOutcome(
            status=ManagedTurnStatus.BLOCKED,
            error_message="Provider does not match PAID_MANAGED_GEMINI entitlement.",
        )
    if schedule is None or schedule.is_active is not True:
        return ManagedTurnOutcome(
            status=ManagedTurnStatus.BLOCKED,
            error_message="An active CreditRateSchedule is required for managed Gemini turns.",
        )

    # 1. Reserve integer micro-credits BEFORE invoking provider
    try:
        reservation = await coordinator.reserve_for_turn(
            tenant=tenant,
            billing_period_id=billing_period_id,
            generation_task_id=generation_task_id,
            attempt_number=attempt_number,
            provider="gemini",
            model_name=schedule.model_name,
            schedule=schedule,
            reservation_micro_credits=reservation_micro_credits,
            db=db,
            environment=environment,
        )
    except InsufficientCreditsError as exc:
        return ManagedTurnOutcome(
            status=ManagedTurnStatus.INSUFFICIENT_CREDITS,
            error_message=str(exc),
        )
    except CreditCoordinatorError as exc:
        return ManagedTurnOutcome(
            status=ManagedTurnStatus.BLOCKED,
            error_message=str(exc),
        )

    # 2. Execute provider inference outside any DB lock/transaction
    response: LLMResponse | None = None
    provider_exc: Exception | None = None
    try:
        response = await provider.generate_reply(
            messages=messages,
            system_prompt=system_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_seconds=timeout_seconds,
        )
    except asyncio.CancelledError:
        # Never release reservation on cancellation/disconnect after dispatch
        coordinator.quarantine_uncertain_outcome(
            reservation=reservation,
            reason="Request cancelled during managed Gemini inference; reservation retained.",
        )
        raise
    except Exception as exc:
        provider_exc = exc

    # 3. Definite pre-execution failure -> release reservation safely
    if provider_exc is not None:
        is_definite = (
            isinstance(provider_exc, LLMConfigurationError)
            or (
                isinstance(provider_exc, LLMProviderError)
                and provider_exc.is_definite_rejection is True
            )
        )
        if is_definite:
            rel = await coordinator.release_on_definite_failure(reservation=reservation)
            if isinstance(rel, CreditReconciliationResult):
                return ManagedTurnOutcome(
                    status=ManagedTurnStatus.RECONCILIATION_REQUIRED,
                    reservation=reservation,
                    reconciliation=rel,
                    error_message=rel.reason,
                )
            return ManagedTurnOutcome(
                status=ManagedTurnStatus.DEFINITE_PRE_DISPATCH_FAILURE,
                reservation=reservation,
                release=rel,
                error_message="Provider definitively rejected request before processing.",
            )

        # Timeout or uncertain error -> retain reservation for reconciliation
        reason = (
            "Provider timed out during managed Gemini inference."
            if isinstance(provider_exc, LLMTimeoutError)
            else f"Uncertain provider error ({type(provider_exc).__name__}); reservation retained."
        )
        recon = coordinator.quarantine_uncertain_outcome(reservation=reservation, reason=reason)
        return ManagedTurnOutcome(
            status=ManagedTurnStatus.RECONCILIATION_REQUIRED,
            reservation=reservation,
            reconciliation=recon,
            error_message=reason,
        )

    # 4. Settle actual usage (missing usage quarantines without releasing or zeroing)
    assert response is not None
    settle = await coordinator.settle_turn(
        reservation=reservation,
        schedule=schedule,
        usage=response.usage,
    )
    if isinstance(settle, CreditReconciliationResult):
        return ManagedTurnOutcome(
            status=ManagedTurnStatus.RECONCILIATION_REQUIRED,
            response=response,
            reservation=reservation,
            reconciliation=settle,
            error_message=settle.reason,
        )

    return ManagedTurnOutcome(
        status=ManagedTurnStatus.COMPLETED,
        response=response,
        reservation=reservation,
        settlement=settle,
    )


@dataclass(frozen=True)
class ManagedStreamEvent:
    """Normalized item emitted by ``stream_managed_gemini_turn``."""

    kind: Literal["delta", "outcome"]
    text: str = ""
    outcome: ManagedTurnOutcome | None = None


async def stream_managed_gemini_turn(
    *,
    entitlement: OrganizationEntitlement,
    provider: BaseLLMProvider,
    coordinator: CreditCoordinator,
    tenant: VerifiedTenantContext,
    billing_period_id: uuid.UUID,
    generation_task_id: uuid.UUID,
    attempt_number: int,
    schedule: CreditRateSchedule,
    reservation_micro_credits: int,
    messages: list[LLMMessage],
    system_prompt: str | None = None,
    temperature: float = 0.7,
    max_tokens: int = 1000,
    timeout_seconds: float = 10.0,
    db: object | None = None,
    environment: str | None = None,
) -> AsyncIterator[ManagedStreamEvent]:
    """Stream one managed-Gemini turn with strict reservation/settlement/cancel safety.

    Yields zero or more ``kind='delta'`` items followed by exactly one
    ``kind='outcome'`` item (unless cancelled via ``asyncio.CancelledError``, in
    which case the reservation is quarantined and cancellation is re-raised).
    """
    if not entitlement.is_allowed or entitlement.mode != InferenceEntitlementMode.PAID_MANAGED_GEMINI:
        yield ManagedStreamEvent(
            kind="outcome",
            outcome=ManagedTurnOutcome(
                status=ManagedTurnStatus.BLOCKED,
                error_message="Managed Gemini entitlement is required.",
            ),
        )
        return
    if tenant.organization_id != entitlement.organization_id:
        yield ManagedStreamEvent(
            kind="outcome",
            outcome=ManagedTurnOutcome(
                status=ManagedTurnStatus.BLOCKED,
                error_message="Tenant organization context does not match entitlement.",
            ),
        )
        return
    if getattr(provider, "provider_name", None) != "gemini":
        yield ManagedStreamEvent(
            kind="outcome",
            outcome=ManagedTurnOutcome(
                status=ManagedTurnStatus.BLOCKED,
                error_message="Provider does not match PAID_MANAGED_GEMINI entitlement.",
            ),
        )
        return
    if schedule is None or schedule.is_active is not True:
        yield ManagedStreamEvent(
            kind="outcome",
            outcome=ManagedTurnOutcome(
                status=ManagedTurnStatus.BLOCKED,
                error_message="An active CreditRateSchedule is required for managed Gemini turns.",
            ),
        )
        return

    # 1. Reserve integer micro-credits BEFORE starting provider stream
    try:
        reservation = await coordinator.reserve_for_turn(
            tenant=tenant,
            billing_period_id=billing_period_id,
            generation_task_id=generation_task_id,
            attempt_number=attempt_number,
            provider="gemini",
            model_name=schedule.model_name,
            schedule=schedule,
            reservation_micro_credits=reservation_micro_credits,
            db=db,
            environment=environment,
        )
    except InsufficientCreditsError as exc:
        yield ManagedStreamEvent(
            kind="outcome",
            outcome=ManagedTurnOutcome(
                status=ManagedTurnStatus.INSUFFICIENT_CREDITS,
                error_message=str(exc),
            ),
        )
        return
    except CreditCoordinatorError as exc:
        yield ManagedStreamEvent(
            kind="outcome",
            outcome=ManagedTurnOutcome(
                status=ManagedTurnStatus.BLOCKED,
                error_message=str(exc),
            ),
        )
        return

    # 2. Stream provider output strictly outside DB locks/transactions with aclosing()
    chunks: list[str] = []
    final_event: LLMStreamEvent | None = None
    stream_exc: Exception | None = None

    try:
        stream_iter = provider.stream_reply(
            messages=messages,
            system_prompt=system_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_seconds=timeout_seconds,
        )
        async with contextlib.aclosing(stream_iter) as stream:
            async for event in stream:
                if event.type == "text_delta":
                    if event.text:
                        chunks.append(event.text)
                        yield ManagedStreamEvent(kind="delta", text=event.text)
                elif event.type == "done":
                    if final_event is None or (final_event.usage is None and event.usage is not None):
                        final_event = event
    except asyncio.CancelledError:
        # Disconnect/cancel after dispatch does NOT prove zero provider usage.
        coordinator.quarantine_uncertain_outcome(
            reservation=reservation,
            reason="Stream cancelled during managed Gemini inference; reservation retained.",
        )
        raise
    except Exception as exc:
        stream_exc = exc

    accumulated = "".join(chunks)

    # 3. Error handling: release ONLY on definite rejection with ZERO emitted output
    if stream_exc is not None:
        is_definite = len(chunks) == 0 and (
            isinstance(stream_exc, LLMConfigurationError)
            or (
                isinstance(stream_exc, LLMProviderError)
                and stream_exc.is_definite_rejection is True
            )
        )
        if is_definite:
            rel = await coordinator.release_on_definite_failure(reservation=reservation)
            if isinstance(rel, CreditReconciliationResult):
                yield ManagedStreamEvent(
                    kind="outcome",
                    outcome=ManagedTurnOutcome(
                        status=ManagedTurnStatus.RECONCILIATION_REQUIRED,
                        reservation=reservation,
                        reconciliation=rel,
                        error_message=rel.reason,
                    ),
                )
                return
            yield ManagedStreamEvent(
                kind="outcome",
                outcome=ManagedTurnOutcome(
                    status=ManagedTurnStatus.DEFINITE_PRE_DISPATCH_FAILURE,
                    reservation=reservation,
                    release=rel,
                    error_message="Provider definitively rejected request before processing.",
                ),
            )
            return

        reason = (
            "Provider timed out during managed Gemini streaming."
            if isinstance(stream_exc, LLMTimeoutError)
            else f"Uncertain provider error during stream ({type(stream_exc).__name__}); reservation retained."
        )
        partial_resp = (
            LLMResponse.model_construct(
                content=accumulated,
                model=(final_event.model if final_event else None) or schedule.model_name,
                usage=None,
                finish_reason="error",
                latency_ms=max(0, final_event.latency_ms) if final_event else 0,
                request_id=final_event.request_id if final_event else None,
            )
            if accumulated
            else None
        )
        recon = coordinator.quarantine_uncertain_outcome(reservation=reservation, reason=reason)
        yield ManagedStreamEvent(
            kind="outcome",
            outcome=ManagedTurnOutcome(
                status=ManagedTurnStatus.RECONCILIATION_REQUIRED,
                response=partial_resp,
                reservation=reservation,
                reconciliation=recon,
                error_message=reason,
            ),
        )
        return

    # 4. Require terminal usage event; NEVER guess or treat missing usage as zero
    if final_event is None or final_event.usage is None:
        reason = "Managed Gemini stream ended without terminal usage event; reservation retained."
        partial_resp = LLMResponse.model_construct(
            content=accumulated,
            model=(final_event.model if final_event else None) or schedule.model_name,
            usage=None,
            finish_reason=(final_event.finish_reason if final_event else None) or "unknown",
            latency_ms=max(0, final_event.latency_ms) if final_event else 0,
            request_id=final_event.request_id if final_event else None,
        )
        recon = coordinator.quarantine_uncertain_outcome(reservation=reservation, reason=reason)
        yield ManagedStreamEvent(
            kind="outcome",
            outcome=ManagedTurnOutcome(
                status=ManagedTurnStatus.RECONCILIATION_REQUIRED,
                response=partial_resp,
                reservation=reservation,
                reconciliation=recon,
                error_message=reason,
            ),
        )
        return

    # 5. Settle actual terminal usage using the exact reservation schedule
    response = LLMResponse(
        content=accumulated,
        model=final_event.model or schedule.model_name,
        usage=final_event.usage,
        finish_reason=final_event.finish_reason or "stop",
        latency_ms=max(0, final_event.latency_ms),
        request_id=final_event.request_id,
    )
    settle = await coordinator.settle_turn(
        reservation=reservation,
        schedule=schedule,
        usage=final_event.usage,
    )
    if isinstance(settle, CreditReconciliationResult):
        yield ManagedStreamEvent(
            kind="outcome",
            outcome=ManagedTurnOutcome(
                status=ManagedTurnStatus.RECONCILIATION_REQUIRED,
                response=response,
                reservation=reservation,
                reconciliation=settle,
                error_message=settle.reason,
            ),
        )
        return

    yield ManagedStreamEvent(
        kind="outcome",
        outcome=ManagedTurnOutcome(
            status=ManagedTurnStatus.COMPLETED,
            response=response,
            reservation=reservation,
            settlement=settle,
        ),
    )
