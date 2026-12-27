"""Application-side credit reservation & settlement coordinator (Stage F.4.3).

Coordinates `CreditLedgerRPCClient` (Stage C.3 / F.4.1) and the pure integer
micro-credit conversion utility (Stage F.2) without performing inference,
session accounting, or public chat orchestration.

Invariants:
- 1 Aptlyst Credit = 1,000,000 micro-credits (integer arithmetic only; zero floats).
- Canonical pool priority: `included` before `purchased` (per org + billing period).
- Active accounts only (never reserve from `closing` or `closed`).
- Rejects inactive, missing, or mismatched `CreditRateSchedule`s.
- Deterministic task/attempt/pool idempotency keys (max 128 chars).
- BYOK requests never reserve or consume Aptlyst Credits (`customer_billed_unknown`,
  `byok-passthrough-v1`).
- Uncertain outcomes retain all reservations for reconciliation (never release on
  timeout, disconnect, partial processing, or missing usage).
- Actual usage exceeding reserved amount records absorbed overrun (`record_overrun`)
  without creating customer debt.
"""

from __future__ import annotations

from dataclasses import dataclass
import enum
import uuid

from app.services.billing.credit_conversion import (
    CreditConversionError,
    CreditRateSchedule,
    convert_usage_to_micro_credits,
)
from app.services.billing.credit_ledger.client import CreditLedgerRPCClient
from app.services.billing.credit_ledger.contract import (
    CreditAccountRecord,
    CreditLedgerValidationError,
    VerifiedTenantContext,
)
from app.services.llm.base import LLMUsage

INCLUDED_POOL_TYPE: str = "included"
PURCHASED_POOL_TYPE: str = "purchased"
POOL_PRIORITY_ORDER: tuple[str, ...] = (INCLUDED_POOL_TYPE, PURCHASED_POOL_TYPE)

BYOK_PROVIDER_COST_STATUS: str = "customer_billed_unknown"
BYOK_PRICING_VERSION: str = "byok-passthrough-v1"


class CreditCoordinatorError(ValueError):
    """Sanitized failure raised for invalid coordinator inputs, schedules, or state."""


class InsufficientCreditsError(CreditCoordinatorError):
    """Raised when eligible active accounts lack enough available micro-credits."""


class CreditCompensationUncertainError(CreditCoordinatorError):
    """Raised when a multi-pool reservation failed and compensation release did not complete."""

    def __init__(self, message: str, *, reconciliation: "CreditReconciliationResult") -> None:
        super().__init__(message)
        self.reconciliation = reconciliation


class CoordinatorOutcomeStatus(str, enum.Enum):
    RESERVED = "reserved"
    SETTLED = "settled"
    SETTLED_WITH_OVERRUN = "settled_with_overrun"
    RELEASED = "released"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    BYOK_NO_DEBIT = "byok_no_debit"


def build_credit_idempotency_key(
    *,
    action: str,
    generation_task_id: uuid.UUID,
    attempt_number: int,
    pool_type: str,
) -> str:
    """Build deterministic idempotency key (`<= 128` chars) scoped to task, attempt, and pool."""
    clean_action = (action or "").strip().lower()
    if clean_action not in ("reserve", "consume", "release", "overrun"):
        raise CreditCoordinatorError(f"Unsupported credit ledger action '{action}'.")
    if not isinstance(generation_task_id, uuid.UUID):
        raise CreditCoordinatorError("generation_task_id must be a UUID.")
    if isinstance(attempt_number, bool) or not isinstance(attempt_number, int) or attempt_number < 1:
        raise CreditCoordinatorError("attempt_number must be a positive integer.")
    clean_pool = (pool_type or "").strip().lower()
    if clean_pool not in POOL_PRIORITY_ORDER:
        raise CreditCoordinatorError(f"Unsupported credit pool_type '{pool_type}'.")
    key = f"{clean_action}:{str(generation_task_id).lower()}:{attempt_number}:{clean_pool}"
    if len(key) > 128:
        raise CreditCoordinatorError("Generated idempotency key exceeds 128 characters.")
    return key


def _require_positive_micro_credits(value: int, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CreditCoordinatorError(f"{field_name} must be a positive integer (micro-credits).")
    return value


def _require_active_schedule(schedule: CreditRateSchedule, model_name: str) -> None:
    if not isinstance(schedule, CreditRateSchedule):
        raise CreditCoordinatorError("schedule must be a CreditRateSchedule.")
    if not schedule.is_active:
        raise CreditCoordinatorError(
            f"Pricing schedule '{schedule.pricing_version}' / '{schedule.conversion_version}' "
            "is inactive; refusing managed credit reservation or settlement."
        )
    if not isinstance(model_name, str) or not model_name.strip():
        raise CreditCoordinatorError("model_name must be a non-empty string.")
    if model_name.strip() != schedule.model_name.strip():
        raise CreditCoordinatorError(
            f"Model '{model_name}' does not match schedule model '{schedule.model_name}'."
        )


def select_eligible_accounts(
    accounts: list[CreditAccountRecord],
    *,
    organization_id: uuid.UUID,
    billing_period_id: uuid.UUID,
) -> list[CreditAccountRecord]:
    """Filter accounts to matching org/period, active status, ordered `included` -> `purchased`."""
    by_pool: dict[str, list[CreditAccountRecord]] = {
        INCLUDED_POOL_TYPE: [],
        PURCHASED_POOL_TYPE: [],
    }
    for acct in accounts:
        if acct.organization_id != organization_id:
            continue
        if acct.billing_period_id != billing_period_id:
            continue
        if acct.status != "active":
            continue
        pool = (acct.pool_type or "").strip().lower()
        if pool not in by_pool:
            continue
        by_pool[pool].append(acct)

    # Sort deterministically by (created_at, id) within each pool priority tier.
    ordered: list[CreditAccountRecord] = []
    for pool in POOL_PRIORITY_ORDER:
        tier = sorted(by_pool[pool], key=lambda a: (a.created_at, str(a.id)))
        ordered.extend(tier)
    return ordered


def plan_pool_allocations(
    eligible_accounts: list[CreditAccountRecord],
    *,
    required_micro_credits: int,
) -> list[tuple[CreditAccountRecord, int]]:
    """Plan integer micro-credit allocations in `included` -> `purchased` priority order."""
    remaining = _require_positive_micro_credits(required_micro_credits, "required_micro_credits")
    if not eligible_accounts:
        raise InsufficientCreditsError("No active eligible credit accounts found.")

    plan: list[tuple[CreditAccountRecord, int]] = []
    for acct in eligible_accounts:
        if remaining <= 0:
            break
        avail = acct.available_credits
        if avail <= 0:
            continue
        take = min(avail, remaining)
        plan.append((acct, take))
        remaining -= take

    if remaining > 0:
        raise InsufficientCreditsError(
            f"Insufficient available micro-credits: short by {remaining}."
        )
    return plan


@dataclass(frozen=True)
class PoolAllocation:
    credit_account_id: uuid.UUID
    organization_id: uuid.UUID
    billing_period_id: uuid.UUID
    pool_type: str
    reserved_micro_credits: int
    reserve_idempotency_key: str


@dataclass(frozen=True)
class CreditReservationHandle:
    status: CoordinatorOutcomeStatus
    tenant: VerifiedTenantContext
    billing_period_id: uuid.UUID
    generation_task_id: uuid.UUID
    attempt_number: int
    provider: str
    model_name: str
    pricing_version: str
    conversion_version: str
    total_reserved_micro_credits: int
    allocations: tuple[PoolAllocation, ...]


@dataclass(frozen=True)
class CreditSettlementResult:
    status: CoordinatorOutcomeStatus
    generation_task_id: uuid.UUID
    attempt_number: int
    pricing_version: str
    conversion_version: str
    actual_micro_credits: int
    consumed_micro_credits: int
    released_micro_credits: int
    overrun_micro_credits: int
    reconciliation_required: bool = False


@dataclass(frozen=True)
class CreditReleaseResult:
    status: CoordinatorOutcomeStatus
    generation_task_id: uuid.UUID
    attempt_number: int
    released_micro_credits: int


@dataclass(frozen=True)
class CreditReconciliationResult:
    status: CoordinatorOutcomeStatus
    generation_task_id: uuid.UUID
    attempt_number: int
    retained_micro_credits: int
    reason: str
    reconciliation_required: bool = True
    allocations: tuple[PoolAllocation, ...] = ()
    completed_actions: tuple[str, ...] = ()


@dataclass(frozen=True)
class BYOKNoDebitResult:
    status: CoordinatorOutcomeStatus = CoordinatorOutcomeStatus.BYOK_NO_DEBIT
    provider_cost_status: str = BYOK_PROVIDER_COST_STATUS
    pricing_version: str = BYOK_PRICING_VERSION
    credits_reserved: int = 0
    credits_consumed: int = 0


def byok_no_debit_result() -> BYOKNoDebitResult:
    """Return the typed zero-Aptlyst-credit-debit outcome for BYOK requests."""
    return BYOKNoDebitResult()


class CreditCoordinator:
    """Coordinates credit discovery, reservation, settlement, release, and reconciliation."""

    def __init__(self, *, client: CreditLedgerRPCClient) -> None:
        self._client = client

    async def reserve_for_turn(
        self,
        *,
        tenant: VerifiedTenantContext,
        billing_period_id: uuid.UUID,
        generation_task_id: uuid.UUID,
        attempt_number: int,
        provider: str,
        model_name: str,
        schedule: CreditRateSchedule,
        reservation_micro_credits: int,
        db: object,
        environment: str | None = None,
    ) -> CreditReservationHandle:
        """Discover eligible accounts and reserve micro-credits (`included` -> `purchased`).

        Stage F.6.3.3: `db` is MANDATORY — omitting or passing `None` fails closed
        so no managed credit reservation can ever bypass authoritative dispute
        verification against persisted PostgreSQL state.
        """
        if not isinstance(tenant, VerifiedTenantContext):
            raise CreditCoordinatorError("VerifiedTenantContext is required.")
        if db is None:
            raise CreditCoordinatorError(
                "Trusted database session context is required to verify dispute status."
            )
        from app.config import settings, validate_deployment_environment
        from app.services.billing.refunds_and_disputes import (
            is_organization_dispute_frozen,
        )

        if environment is None:
            try:
                _, is_prod = validate_deployment_environment(
                    getattr(settings, "environment", None)
                )
            except ValueError as exc:
                raise CreditCoordinatorError(
                    "Invalid deployment environment provenance; failing closed."
                ) from exc
            required_env = "live" if is_prod else "test"
        else:
            required_env = environment.strip().lower()
            if required_env not in ("test", "live"):
                raise CreditCoordinatorError(
                    "Environment must be 'test' or 'live'; failing closed."
                )

        try:
            frozen = await is_organization_dispute_frozen(
                db,  # type: ignore[arg-type]
                organization_id=tenant.organization_id,
                environment=required_env,
            )
        except CreditCoordinatorError:
            raise
        except Exception as exc:
            raise CreditCoordinatorError(
                "Unable to verify payment dispute status; failing closed."
            ) from exc

        if frozen:
            raise CreditCoordinatorError(
                "Credit reservations are frozen while a payment dispute is unresolved."
            )
        if not isinstance(billing_period_id, uuid.UUID):
            raise CreditCoordinatorError("billing_period_id must be a UUID.")
        _require_active_schedule(schedule, model_name)
        req_amt = _require_positive_micro_credits(
            reservation_micro_credits, "reservation_micro_credits"
        )

        clean_provider = (provider or "").strip().lower()
        if clean_provider != "gemini":
            raise CreditCoordinatorError(
                f"Managed credit reservations are restricted to 'gemini', got '{provider}'."
            )

        discovered = await self._client.list_credit_accounts(
            tenant=tenant,
            billing_period_id=billing_period_id,
            pool_type=None,
            limit=100,
            offset=0,
        )
        eligible = select_eligible_accounts(
            discovered,
            organization_id=tenant.organization_id,
            billing_period_id=billing_period_id,
        )
        plan = plan_pool_allocations(eligible, required_micro_credits=req_amt)

        allocations: list[PoolAllocation] = []
        try:
            for acct, amt in plan:
                idem_key = build_credit_idempotency_key(
                    action="reserve",
                    generation_task_id=generation_task_id,
                    attempt_number=attempt_number,
                    pool_type=acct.pool_type,
                )
                await self._client.reserve_credits(
                    tenant=tenant,
                    credit_account_id=acct.id,
                    billing_period_id=billing_period_id,
                    pool_type=acct.pool_type,
                    amount_credits=amt,
                    idempotency_key=idem_key,
                    generation_task_id=generation_task_id,
                    provider=clean_provider,
                    model_name=model_name.strip(),
                    conversion_version=schedule.conversion_version,
                )
                allocations.append(
                    PoolAllocation(
                        credit_account_id=acct.id,
                        organization_id=tenant.organization_id,
                        billing_period_id=billing_period_id,
                        pool_type=acct.pool_type,
                        reserved_micro_credits=amt,
                        reserve_idempotency_key=idem_key,
                    )
                )
        except Exception as reserve_exc:
            # Best-effort release of any already-reserved earlier pool allocation.
            # Never swallow compensation failures or report safe rollback when any
            # allocation may still be held.
            failed_releases: list[PoolAllocation] = []
            released_keys: list[str] = []
            for prior in reversed(allocations):
                rel_key = build_credit_idempotency_key(
                    action="release",
                    generation_task_id=generation_task_id,
                    attempt_number=attempt_number,
                    pool_type=prior.pool_type,
                )
                try:
                    await self._client.release_credits(
                        tenant=tenant,
                        credit_account_id=prior.credit_account_id,
                        billing_period_id=prior.billing_period_id,
                        pool_type=prior.pool_type,
                        amount_credits=prior.reserved_micro_credits,
                        idempotency_key=rel_key,
                        generation_task_id=generation_task_id,
                        provider=clean_provider,
                        model_name=model_name.strip(),
                        conversion_version=schedule.conversion_version,
                    )
                    released_keys.append(rel_key)
                except Exception:
                    failed_releases.append(prior)

            if failed_releases:
                retained = sum(a.reserved_micro_credits for a in failed_releases)
                recon = CreditReconciliationResult(
                    status=CoordinatorOutcomeStatus.RECONCILIATION_REQUIRED,
                    generation_task_id=generation_task_id,
                    attempt_number=attempt_number,
                    retained_micro_credits=retained,
                    reason=(
                        f"Multi-pool reservation failed ({type(reserve_exc).__name__}) and "
                        f"compensation release failed for {len(failed_releases)} allocation(s)."
                    ),
                    reconciliation_required=True,
                    allocations=tuple(failed_releases),
                    completed_actions=tuple(released_keys),
                )
                raise CreditCompensationUncertainError(
                    recon.reason,
                    reconciliation=recon,
                ) from None
            raise

        return CreditReservationHandle(
            status=CoordinatorOutcomeStatus.RESERVED,
            tenant=tenant,
            billing_period_id=billing_period_id,
            generation_task_id=generation_task_id,
            attempt_number=attempt_number,
            provider=clean_provider,
            model_name=model_name.strip(),
            pricing_version=schedule.pricing_version,
            conversion_version=schedule.conversion_version,
            total_reserved_micro_credits=req_amt,
            allocations=tuple(allocations),
        )

    async def settle_turn(
        self,
        *,
        reservation: CreditReservationHandle,
        schedule: CreditRateSchedule,
        usage: LLMUsage | None,
    ) -> CreditSettlementResult | CreditReconciliationResult:
        """Settle actual usage against a reservation; missing usage quarantines instead of zeroing."""
        _require_active_schedule(schedule, reservation.model_name)
        if (
            schedule.pricing_version != reservation.pricing_version
            or schedule.conversion_version != reservation.conversion_version
        ):
            raise CreditCoordinatorError(
                "Settlement schedule version does not match the version captured at reservation time."
            )

        if usage is None:
            return self.quarantine_uncertain_outcome(
                reservation=reservation,
                reason="Missing final provider usage metadata; retaining reservation for reconciliation.",
            )

        try:
            converted = convert_usage_to_micro_credits(
                schedule=schedule,
                model_name=reservation.model_name,
                usage=usage,
            )
        except CreditConversionError:
            return self.quarantine_uncertain_outcome(
                reservation=reservation,
                reason="Provider usage metadata could not be converted safely; retaining reservation.",
            )

        remaining_to_consume = converted.micro_credits
        consumed_total = 0
        released_total = 0
        completed_actions: list[str] = []

        try:
            for alloc in reservation.allocations:
                take = min(alloc.reserved_micro_credits, remaining_to_consume)
                leftover = alloc.reserved_micro_credits - take

                if take > 0:
                    consume_key = build_credit_idempotency_key(
                        action="consume",
                        generation_task_id=reservation.generation_task_id,
                        attempt_number=reservation.attempt_number,
                        pool_type=alloc.pool_type,
                    )
                    await self._client.consume_credits(
                        tenant=reservation.tenant,
                        credit_account_id=alloc.credit_account_id,
                        billing_period_id=alloc.billing_period_id,
                        pool_type=alloc.pool_type,
                        amount_credits=take,
                        idempotency_key=consume_key,
                        generation_task_id=reservation.generation_task_id,
                        provider=reservation.provider,
                        model_name=reservation.model_name,
                        conversion_version=reservation.conversion_version,
                    )
                    completed_actions.append(consume_key)
                    consumed_total += take
                    remaining_to_consume -= take

                if leftover > 0:
                    rel_key = build_credit_idempotency_key(
                        action="release",
                        generation_task_id=reservation.generation_task_id,
                        attempt_number=reservation.attempt_number,
                        pool_type=alloc.pool_type,
                    )
                    await self._client.release_credits(
                        tenant=reservation.tenant,
                        credit_account_id=alloc.credit_account_id,
                        billing_period_id=alloc.billing_period_id,
                        pool_type=alloc.pool_type,
                        amount_credits=leftover,
                        idempotency_key=rel_key,
                        generation_task_id=reservation.generation_task_id,
                        provider=reservation.provider,
                        model_name=reservation.model_name,
                        conversion_version=reservation.conversion_version,
                    )
                    completed_actions.append(rel_key)
                    released_total += leftover

            overrun_amt = remaining_to_consume
            if overrun_amt > 0:
                # Record absorbed overrun against the last allocated account (never creates customer debt).
                target_alloc = reservation.allocations[-1]
                overrun_key = build_credit_idempotency_key(
                    action="overrun",
                    generation_task_id=reservation.generation_task_id,
                    attempt_number=reservation.attempt_number,
                    pool_type=target_alloc.pool_type,
                )
                await self._client.record_overrun(
                    tenant=reservation.tenant,
                    credit_account_id=target_alloc.credit_account_id,
                    billing_period_id=target_alloc.billing_period_id,
                    pool_type=target_alloc.pool_type,
                    amount_credits=overrun_amt,
                    idempotency_key=overrun_key,
                    generation_task_id=reservation.generation_task_id,
                    provider=reservation.provider,
                    model_name=reservation.model_name,
                    conversion_version=reservation.conversion_version,
                )
                completed_actions.append(overrun_key)
        except Exception as exc:
            retained = max(
                0,
                reservation.total_reserved_micro_credits - consumed_total - released_total,
            )
            return CreditReconciliationResult(
                status=CoordinatorOutcomeStatus.RECONCILIATION_REQUIRED,
                generation_task_id=reservation.generation_task_id,
                attempt_number=reservation.attempt_number,
                retained_micro_credits=retained,
                reason=f"Partial settlement failure ({type(exc).__name__}); reconciliation required.",
                reconciliation_required=True,
                allocations=reservation.allocations,
                completed_actions=tuple(completed_actions),
            )

        status = (
            CoordinatorOutcomeStatus.SETTLED_WITH_OVERRUN
            if overrun_amt > 0
            else CoordinatorOutcomeStatus.SETTLED
        )
        return CreditSettlementResult(
            status=status,
            generation_task_id=reservation.generation_task_id,
            attempt_number=reservation.attempt_number,
            pricing_version=reservation.pricing_version,
            conversion_version=reservation.conversion_version,
            actual_micro_credits=converted.micro_credits,
            consumed_micro_credits=consumed_total,
            released_micro_credits=released_total,
            overrun_micro_credits=overrun_amt,
        )

    async def release_on_definite_failure(
        self,
        *,
        reservation: CreditReservationHandle,
    ) -> CreditReleaseResult | CreditReconciliationResult:
        """Release all reserved micro-credits after a definite pre-processing failure."""
        released = 0
        completed_actions: list[str] = []
        failed_allocs: list[PoolAllocation] = []
        for alloc in reservation.allocations:
            rel_key = build_credit_idempotency_key(
                action="release",
                generation_task_id=reservation.generation_task_id,
                attempt_number=reservation.attempt_number,
                pool_type=alloc.pool_type,
            )
            try:
                await self._client.release_credits(
                    tenant=reservation.tenant,
                    credit_account_id=alloc.credit_account_id,
                    billing_period_id=alloc.billing_period_id,
                    pool_type=alloc.pool_type,
                    amount_credits=alloc.reserved_micro_credits,
                    idempotency_key=rel_key,
                    generation_task_id=reservation.generation_task_id,
                    provider=reservation.provider,
                    model_name=reservation.model_name,
                    conversion_version=reservation.conversion_version,
                )
                completed_actions.append(rel_key)
                released += alloc.reserved_micro_credits
            except Exception:
                failed_allocs.append(alloc)

        if failed_allocs:
            retained = sum(a.reserved_micro_credits for a in failed_allocs)
            return CreditReconciliationResult(
                status=CoordinatorOutcomeStatus.RECONCILIATION_REQUIRED,
                generation_task_id=reservation.generation_task_id,
                attempt_number=reservation.attempt_number,
                retained_micro_credits=retained,
                reason=f"Partial release failure for {len(failed_allocs)} allocation(s); reconciliation required.",
                reconciliation_required=True,
                allocations=tuple(failed_allocs),
                completed_actions=tuple(completed_actions),
            )
        return CreditReleaseResult(
            status=CoordinatorOutcomeStatus.RELEASED,
            generation_task_id=reservation.generation_task_id,
            attempt_number=reservation.attempt_number,
            released_micro_credits=released,
        )

    def quarantine_uncertain_outcome(
        self,
        *,
        reservation: CreditReservationHandle,
        reason: str,
    ) -> CreditReconciliationResult:
        """Retain all reservations for reconciliation without making any release RPC calls."""
        return CreditReconciliationResult(
            status=CoordinatorOutcomeStatus.RECONCILIATION_REQUIRED,
            generation_task_id=reservation.generation_task_id,
            attempt_number=reservation.attempt_number,
            retained_micro_credits=reservation.total_reserved_micro_credits,
            reason=reason,
            reconciliation_required=True,
            allocations=reservation.allocations,
        )
