"""Payment-independent refunds, support-approval provenance, and disputes (Stage F.6.3 / F.6.3.1).

Approved commercial policies & hardening enforced:
- Refunds are NEVER automatic or unconditional: every refund requires an explicit
  support-approved `BillingRefundApproval` created with a server-verified
  `VerifiedSupportApproverContext` (`support_admin` or `billing_operator` — never
  an ordinary organization member or raw caller-supplied UUID).
- Refund approval recovery: `approval.status` transitions to `'applied'` ONLY
  AFTER the corresponding refund operation (including `apply_credit_reversal` RPC)
  durably succeeds. Failed/uncertain RPCs leave the approval recoverable in
  `'approved'` state for safe idempotent retry.
- Target binding: every refund verifies `approval.target_id` matches the target
  subscription, credit account, or prepaid session pack.
- Closed-account purchased-credit refunds: eligibility honestly distinguishes
  genuinely unused, unexpired, unreserved purchased credits from consumed,
  expired, and reserved credits without ever reopening closed accounts or
  creating negative balances.
- Subscription full refund: immediately revokes paid access (read-only dashboard,
  data & audit history preserved). Partial refund does NOT auto-cancel.
- Prepaid session-pack refunds: unused unreserved sessions only. Fully refunded
  packs become `'voided'` while preserving original `granted_sessions` provenance.
- Disputes / chargebacks are distinct from normal refunds:
  - Open dispute derives frozen session/credit amounts from authoritative
    persisted records (never arbitrary caller-supplied integers), restricts paid
    features (`dispute_frozen=True`), blocks new visitor conversations on
    published chatbots, and allows existing active conversations to continue.
  - Won: unfreezes dispute without resurrecting independently restricted/expired
    subscriptions.
  - Lost: revokes paid access permanently while preserving all audit records.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal
import uuid

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import CurrentUser, get_current_user

from app.models.commercial_lifecycle import (
    BillingDispute,
    BillingRefundApproval,
    SupportBillingAuditLog,
    SupportOperator,
)
from app.models.runtime_config_and_sessions import PrepaidSessionPack
from app.models.subscription import Subscription, SubscriptionStatus
from app.models.system_principal import SystemBillingPrincipal
from app.services.billing.credit_ledger.client import CreditLedgerRPCClient
from app.services.billing.credit_ledger.contract import (
    CreditAccountRecord,
    CreditLedgerReversalRecord,
    VerifiedTenantContext,
)
from app.services.billing.lifecycle_service import (
    BillingLifecycleTenantError,
    BillingLifecycleValidationError,
)


class RefundNotApprovedError(Exception):
    """Raised when a refund is attempted without verified support approval."""


class RefundAuthorizationError(Exception):
    """Raised when caller is not a server-verified support/billing operator."""


class RefundEligibilityError(Exception):
    """Raised when requested refund violates eligibility, target, or reservation rules."""


class DisputeError(Exception):
    """Base error for payment dispute lifecycle operations."""


_ALLOWED_APPROVER_ROLES: frozenset[str] = frozenset({"support_admin", "billing_operator"})
# Module-private provenance seal: callers cannot construct VerifiedSupportApproverContext
# directly (even with a genuine persisted support operator UUID).
_SUPPORT_AUTH_PROVENANCE_TOKEN: object = object()


@dataclass(frozen=True)
class VerifiedSupportApproverContext:
    """Sealed server-side proof of an authenticated, persisted support operator.

    Issued ONLY by `authenticate_and_verify_support_operator(...)` after verifying
    the Supabase JWT via `app.auth.dependencies.get_current_user(...)` and checking
    `public.support_operators`. Direct construction raises `RefundAuthorizationError`.
    """

    user_id: uuid.UUID
    role: Literal["support_admin", "billing_operator"]
    source: Literal["server_verified_support"] = "server_verified_support"
    requester_user_id: uuid.UUID | None = None
    _auth_seal: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.user_id, uuid.UUID):
            raise RefundAuthorizationError("Verified support approver user_id must be a UUID.")
        if self.role not in _ALLOWED_APPROVER_ROLES:
            raise RefundAuthorizationError(
                f"Role '{self.role}' is not authorized to approve refunds."
            )
        if self.source != "server_verified_support":
            raise RefundAuthorizationError("Invalid support approver provenance source.")
        if self._auth_seal is not _SUPPORT_AUTH_PROVENANCE_TOKEN:
            raise RefundAuthorizationError(
                "Caller-constructed VerifiedSupportApproverContext is prohibited; "
                "support identity must come from authenticate_and_verify_support_operator()."
            )


def _assert_sealed_support_context(actor: object) -> VerifiedSupportApproverContext:
    if (
        not isinstance(actor, VerifiedSupportApproverContext)
        or actor._auth_seal is not _SUPPORT_AUTH_PROVENANCE_TOKEN
    ):
        raise RefundAuthorizationError(
            "Sealed VerifiedSupportApproverContext from server-side JWT authentication is required."
        )
    return actor


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _require_non_empty(value: str, field_name: str) -> str:
    clean = (value or "").strip() if isinstance(value, str) else ""
    if not clean:
        raise BillingLifecycleValidationError(f"{field_name} must be non-empty.")
    return clean


async def _validate_persisted_support_operator(
    db: AsyncSession,
    actor_user_id: uuid.UUID,
    *,
    required_roles: tuple[str, ...] = ("support_admin", "billing_operator"),
) -> SupportOperator:
    """Validate an already-authenticated human actor against persisted tables.

    Returns the plain `SupportOperator` row — NEVER issues a sealed
    `VerifiedSupportApproverContext`. Only `authenticate_and_verify_support_operator()`
    may construct sealed contexts after Supabase JWT verification.
    """
    if not isinstance(actor_user_id, uuid.UUID) or actor_user_id == uuid.UUID(int=0):
        raise RefundAuthorizationError("Support operator user_id must be a non-nil UUID.")

    sys_principal = (
        await db.execute(
            select(SystemBillingPrincipal.id)
            .where(SystemBillingPrincipal.id == actor_user_id)
            .limit(1)
        )
    ).scalar_one_or_none()
    if sys_principal is not None:
        raise RefundAuthorizationError(
            "System billing worker principals cannot act as human support operators."
        )

    operator = (
        await db.execute(
            select(SupportOperator).where(SupportOperator.user_id == actor_user_id)
        )
    ).scalar_one_or_none()
    if operator is None:
        raise RefundAuthorizationError("Support operator is not registered.")
    if operator.status != "active" or operator.revoked_at is not None:
        raise RefundAuthorizationError("Support operator is revoked.")
    if operator.role not in _ALLOWED_APPROVER_ROLES or operator.role not in required_roles:
        raise RefundAuthorizationError(
            f"Support operator role '{operator.role}' is not authorized for this action."
        )
    return operator


async def authenticate_and_verify_support_operator(
    db: AsyncSession,
    *,
    credentials: HTTPAuthorizationCredentials | None,
    required_roles: tuple[str, ...] = ("support_admin", "billing_operator"),
) -> VerifiedSupportApproverContext:
    """SOLE trusted issuer of sealed `VerifiedSupportApproverContext` objects.

    Derives human actor identity exclusively from the cryptographically verified Supabase
    JWT (`app.auth.dependencies.get_current_user`), validates the persisted active
    `support_operators` record (and rejects worker principals), and issues the sealed
    context only after both checks succeed.
    """
    try:
        current_user: CurrentUser = await get_current_user(credentials)
    except HTTPException as exc:
        raise RefundAuthorizationError(
            f"Support operator authentication failed ({exc.status_code})."
        ) from exc
    operator = await _validate_persisted_support_operator(
        db,
        current_user.id,
        required_roles=required_roles,
    )
    return VerifiedSupportApproverContext(
        user_id=operator.user_id,
        role=operator.role,  # type: ignore[arg-type]
        source="server_verified_support",
        _auth_seal=_SUPPORT_AUTH_PROVENANCE_TOKEN,
    )


async def record_support_audit_log(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor: VerifiedSupportApproverContext,
    action: str,
    decision: Literal[
        "pending_review",
        "approved",
        "rejected",
        "awaiting_external_execution",
        "completed",
        "failed",
    ],
    target_type: Literal[
        "subscription",
        "purchased_credits",
        "session_pack",
        "dispute",
        "refund_approval",
    ],
    target_id: uuid.UUID,
    previous_state: str | None,
    resulting_state: str,
    reason: str,
    idempotency_key: str,
    reference_id: str | None = None,
) -> SupportBillingAuditLog:
    """Append an immutable, tenant-safe support audit entry using PostgreSQL clock time."""
    db_now = _ensure_utc((await db.execute(select(func.clock_timestamp()))).scalar_one())
    entry = SupportBillingAuditLog(
        id=uuid.uuid4(),
        organization_id=organization_id,
        support_actor_user_id=actor.user_id,
        support_actor_role=actor.role,
        action=_require_non_empty(action, "action"),
        decision=decision,
        target_type=target_type,
        target_id=target_id,
        previous_state=previous_state,
        resulting_state=_require_non_empty(resulting_state, "resulting_state"),
        reason=_require_non_empty(reason, "reason"),
        reference_id=reference_id[:128] if reference_id else None,
        idempotency_key=_require_non_empty(idempotency_key, "idempotency_key"),
        created_at=db_now,
    )
    db.add(entry)
    await db.flush()
    return entry


async def create_support_refund_approval_verified(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    refund_scope: Literal["subscription", "purchased_credits", "session_pack"],
    target_id: uuid.UUID,
    requested_amount: int,
    approved_amount: int,
    reason: str,
    actor_user_id: VerifiedSupportApproverContext,
    idempotency_key: str,
    required_roles: tuple[str, ...] = ("support_admin", "billing_operator"),
) -> BillingRefundApproval:
    """Create a refund approval ONLY for a sealed server-authenticated support operator
    whose persisted `support_operators` record is re-verified immediately before mutation.
    """
    sealed = _assert_sealed_support_context(actor_user_id)
    await _validate_persisted_support_operator(
        db, sealed.user_id, required_roles=required_roles
    )
    verified_actor = sealed
    clean_reason = _require_non_empty(reason, "reason")
    clean_idem = _require_non_empty(idempotency_key, "idempotency_key")
    if refund_scope not in ("subscription", "purchased_credits", "session_pack"):
        raise BillingLifecycleValidationError(f"Unsupported refund_scope '{refund_scope}'.")
    if approved_amount < 0 or requested_amount < 0 or approved_amount > requested_amount:
        raise BillingLifecycleValidationError("Invalid refund approval amounts.")

    existing = (
        await db.execute(
            select(BillingRefundApproval).where(
                BillingRefundApproval.organization_id == organization_id,
                BillingRefundApproval.idempotency_key == clean_idem,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        if (
            existing.refund_scope != refund_scope
            or existing.target_id != target_id
            or existing.approved_amount != approved_amount
        ):
            raise RefundEligibilityError(
                "Refund approval idempotency_key conflict with existing approval."
            )
        return existing

    approval = BillingRefundApproval(
        id=uuid.uuid4(),
        organization_id=organization_id,
        refund_scope=refund_scope,
        target_id=target_id,
        requested_amount=requested_amount,
        approved_amount=approved_amount,
        reason=clean_reason,
        approved_by_user_id=verified_actor.user_id,
        idempotency_key=clean_idem,
        status="approved",
    )
    db.add(approval)
    await db.flush()
    await record_support_audit_log(
        db,
        organization_id=organization_id,
        actor=verified_actor,
        action="refund_approval_created",
        decision="awaiting_external_execution",
        target_type="refund_approval",
        target_id=approval.id,
        previous_state="pending_review",
        resulting_state="approved",
        reason=clean_reason,
        idempotency_key=f"refund_approval:{clean_idem}",
        reference_id=str(target_id),
    )
    await db.commit()
    await db.refresh(approval)
    return approval


async def resolve_payment_dispute_by_support(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    dispute_id: uuid.UUID,
    outcome: Literal["won", "lost"],
    actor_user_id: VerifiedSupportApproverContext,
    reason: str,
    idempotency_key: str,
) -> BillingDispute:
    """Resolve an open dispute ONLY for a sealed server-authenticated support operator
    whose persisted `support_operators` record is re-verified immediately before mutation.
    """
    sealed = _assert_sealed_support_context(actor_user_id)
    await _validate_persisted_support_operator(db, sealed.user_id)
    verified_actor = sealed
    clean_reason = _require_non_empty(reason, "reason")
    clean_idem = _require_non_empty(idempotency_key, "idempotency_key")

    existing = (
        await db.execute(
            select(BillingDispute)
            .where(
                BillingDispute.id == dispute_id,
                BillingDispute.organization_id == organization_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if existing is None:
        raise BillingLifecycleTenantError("Dispute not found for organization.")
    prev_status = existing.status

    dispute = await resolve_payment_dispute(
        db,
        organization_id=organization_id,
        dispute_id=dispute_id,
        outcome=outcome,
        commit=False,
    )
    if prev_status == "open":
        await record_support_audit_log(
            db,
            organization_id=organization_id,
            actor=verified_actor,
            action="dispute_resolved",
            decision="completed",
            target_type="dispute",
            target_id=dispute.id,
            previous_state=prev_status,
            resulting_state=dispute.status,
            reason=clean_reason,
            idempotency_key=f"dispute_resolve:{clean_idem}",
            reference_id=dispute.provider_dispute_id,
        )
    await db.commit()
    await db.refresh(dispute)
    return dispute


async def create_support_refund_approval(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    refund_scope: Literal["subscription", "purchased_credits", "session_pack"],
    target_id: uuid.UUID,
    requested_amount: int,
    approved_amount: int,
    reason: str,
    approver: VerifiedSupportApproverContext,
    idempotency_key: str,
) -> BillingRefundApproval:
    """Backward-compatible safe wrapper that NEVER trusts a caller-constructed context.

    Delegates unconditionally to `create_support_refund_approval_verified(...)`,
    which re-verifies the operator's persisted identity, active status, and claimed
    role against `public.support_operators` (and rejects worker principals) before
    writing the approval and atomic append-only audit log entry.
    """
    sealed = _assert_sealed_support_context(approver)
    return await create_support_refund_approval_verified(
        db,
        organization_id=organization_id,
        refund_scope=refund_scope,
        target_id=target_id,
        requested_amount=requested_amount,
        approved_amount=approved_amount,
        reason=reason,
        actor_user_id=sealed,
        idempotency_key=idempotency_key,
        required_roles=(sealed.role,),
    )


async def _load_verified_approval(
    db: AsyncSession,
    *,
    approval_id: uuid.UUID | None,
    organization_id: uuid.UUID,
    expected_scope: str,
    expected_target_id: uuid.UUID,
) -> BillingRefundApproval:
    if approval_id is None:
        raise RefundNotApprovedError("Support approval_id is required for every refund.")
    approval = (
        await db.execute(
            select(BillingRefundApproval)
            .where(
                BillingRefundApproval.id == approval_id,
                BillingRefundApproval.organization_id == organization_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if approval is None:
        raise RefundNotApprovedError("Verified support refund approval not found for organization.")
    if approval.refund_scope != expected_scope:
        raise RefundEligibilityError(
            f"Approval scope '{approval.refund_scope}' does not match '{expected_scope}'."
        )
    if approval.target_id != expected_target_id:
        raise RefundEligibilityError("Approval target_id does not match the requested refund target.")
    return approval


@dataclass(frozen=True)
class CreditRefundEligibility:
    eligible_micro_credits: int
    blocked_by_reservation_micro_credits: int
    non_refundable_consumed_micro_credits: int
    non_refundable_expired_micro_credits: int
    account_status: str
    requires_reconciliation_without_reopen: bool = False


def evaluate_purchased_credit_refund_eligibility(
    account: CreditAccountRecord,
) -> CreditRefundEligibility:
    """Compute exact refundable unused purchased credits (consumed/expired/reserved excluded).

    For `closed` accounts:
    - Expired credits (including those expired under the 10-day inactivity policy)
      are strictly non-refundable (`expired_credits` subtracted).
    - If genuinely unused/unexpired/unreserved balance remains on a closed account,
      it is reported as eligible with `requires_reconciliation_without_reopen=True`
      so it can be refunded via append-only reversal records without reopening.
    """
    if account.pool_type != "purchased":
        raise RefundEligibilityError("Credit refund eligibility applies only to purchased credit accounts.")
    available = max(0, account.available_credits)
    return CreditRefundEligibility(
        eligible_micro_credits=available,
        blocked_by_reservation_micro_credits=account.reserved_credits,
        non_refundable_consumed_micro_credits=account.consumed_credits,
        non_refundable_expired_micro_credits=account.expired_credits,
        account_status=account.status,
        requires_reconciliation_without_reopen=(account.status == "closed" and available > 0),
    )


@dataclass(frozen=True)
class SubscriptionRefundResult:
    """Result of an internal subscription entitlement refund adjustment.

    NOTE: `external_refund_status` is strictly `'pending_provider_confirmation'`
    because Razorpay monetary refund execution is deferred and never assumed
    completed by internal database adjustments alone.
    """

    action: Literal["revoked_full_refund", "retained_partial_refund", "already_applied"]
    subscription_id: uuid.UUID
    organization_id: uuid.UUID
    status: SubscriptionStatus
    dashboard_read_only: bool
    external_refund_status: Literal["pending_provider_confirmation"] = "pending_provider_confirmation"


async def apply_approved_subscription_refund(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    subscription_id: uuid.UUID,
    environment: str,
    approval_id: uuid.UUID | None,
    is_full_refund: bool,
) -> SubscriptionRefundResult:
    """Apply a support-approved subscription refund atomically inside a single DB transaction."""
    approval = await _load_verified_approval(
        db,
        approval_id=approval_id,
        organization_id=organization_id,
        expected_scope="subscription",
        expected_target_id=subscription_id,
    )
    pair = (
        await db.execute(
            select(Subscription, func.clock_timestamp())
            .where(
                Subscription.id == subscription_id,
                Subscription.organization_id == organization_id,
            )
            .with_for_update()
        )
    ).one_or_none()
    if pair is None:
        await db.rollback()
        raise BillingLifecycleTenantError("Subscription not found for organization.")
    sub, db_now = pair
    if (getattr(sub, "environment", "") or "").strip().lower() != environment.strip().lower():
        await db.rollback()
        raise BillingLifecycleTenantError("Environment mismatch on subscription refund.")

    if approval.status == "applied":
        is_ro = sub.status in (
            SubscriptionStatus.canceled,
            SubscriptionStatus.unpaid,
            SubscriptionStatus.incomplete_expired,
            SubscriptionStatus.paused,
        )
        await db.commit()
        return SubscriptionRefundResult(
            action="already_applied",
            subscription_id=sub.id,
            organization_id=organization_id,
            status=sub.status,
            dashboard_read_only=is_ro,
        )

    approval.status = "applied"
    if is_full_refund:
        sub.status = SubscriptionStatus.canceled
        sub.canceled_at = sub.canceled_at or _ensure_utc(db_now)
        sub.inactive_since = sub.inactive_since or _ensure_utc(db_now)
        sub.pending_plan_tier = None
        sub.pending_plan_effective_at = None
        await db.commit()
        return SubscriptionRefundResult(
            action="revoked_full_refund",
            subscription_id=sub.id,
            organization_id=organization_id,
            status=sub.status,
            dashboard_read_only=True,
        )

    await db.commit()
    return SubscriptionRefundResult(
        action="retained_partial_refund",
        subscription_id=sub.id,
        organization_id=organization_id,
        status=sub.status,
        dashboard_read_only=False,
    )


async def apply_approved_purchased_credit_refund(
    db: AsyncSession,
    *,
    tenant: VerifiedTenantContext,
    credit_client: CreditLedgerRPCClient,
    credit_account_id: uuid.UUID,
    billing_period_id: uuid.UUID,
    original_entry_id: uuid.UUID,
    approval_id: uuid.UUID | None,
    requested_refund_micros: int,
    idempotency_key: str,
    actor_user_id: uuid.UUID,
    account_snapshot: CreditAccountRecord,
) -> CreditLedgerReversalRecord:
    """Refund eligible unused purchased credits with crash/failure-safe approval state.

    Guarantees:
    - Approval stays in `'approved'` state until `credit_client.apply_credit_reversal`
      durably returns success (never prematurely marked `'applied'` before the RPC).
    - If the RPC fails or times out, retrying with the same `idempotency_key` safely
      completes without double-refunding.
    - Blocks immediate refund of reserved credits until in-flight inference resolves.
    - Never reopens closed accounts; records shortfalls for reconciliation.
    """
    if (
        isinstance(requested_refund_micros, bool)
        or not isinstance(requested_refund_micros, int)
        or requested_refund_micros <= 0
    ):
        raise BillingLifecycleValidationError("requested_refund_micros must be a positive integer.")

    approval = await _load_verified_approval(
        db,
        approval_id=approval_id,
        organization_id=tenant.organization_id,
        expected_scope="purchased_credits",
        expected_target_id=credit_account_id,
    )
    if requested_refund_micros > approval.approved_amount:
        await db.rollback()
        raise RefundEligibilityError("Requested refund exceeds support-approved amount.")

    elig = evaluate_purchased_credit_refund_eligibility(account_snapshot)
    if (
        elig.blocked_by_reservation_micro_credits > 0
        and requested_refund_micros > elig.eligible_micro_credits
    ):
        await db.rollback()
        raise RefundEligibilityError(
            "Requested refund overlaps active reserved credits; wait for inference resolution."
        )

    reason = approval.reason
    approval_uuid = approval.id
    # Release local lock BEFORE calling external credit-ledger RPC.
    # Approval intentionally remains status='approved' until RPC succeeds!
    await db.rollback()

    reversal = await credit_client.apply_credit_reversal(
        tenant=tenant,
        credit_account_id=credit_account_id,
        billing_period_id=billing_period_id,
        pool_type="purchased",
        original_entry_id=original_entry_id,
        requested_amount_credits=requested_refund_micros,
        idempotency_key=idempotency_key,
        reason=reason,
        actor_user_id=actor_user_id,
        approval_id=approval_uuid,
    )

    # Mark approval applied ONLY after the ledger RPC durably succeeded.
    approval_u = (
        await db.execute(
            select(BillingRefundApproval)
            .where(
                BillingRefundApproval.id == approval_uuid,
                BillingRefundApproval.organization_id == tenant.organization_id,
            )
            .with_for_update()
        )
    ).scalar_one()
    if approval_u.status != "applied":
        approval_u.status = "applied"
    await db.commit()
    return reversal


@dataclass(frozen=True)
class SessionPackRefundResult:
    """Result of an internal prepaid session-pack balance adjustment.

    NOTE: Does NOT confirm an external monetary refund (`external_refund_status`
    remains `'pending_provider_confirmation'`).
    """

    pack_id: uuid.UUID
    refunded_sessions: int
    remaining_sessions: int
    pack_status: str
    already_applied: bool = False
    external_refund_status: Literal["pending_provider_confirmation"] = "pending_provider_confirmation"


async def apply_approved_session_pack_refund(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    pack_id: uuid.UUID,
    approval_id: uuid.UUID | None,
    requested_sessions: int,
) -> SessionPackRefundResult:
    """Refund strictly unused sessions from a prepaid pack; void pack if fully emptied."""
    if isinstance(requested_sessions, bool) or not isinstance(requested_sessions, int) or requested_sessions <= 0:
        raise BillingLifecycleValidationError("requested_sessions must be a positive integer.")

    approval = await _load_verified_approval(
        db,
        approval_id=approval_id,
        organization_id=organization_id,
        expected_scope="session_pack",
        expected_target_id=pack_id,
    )
    if requested_sessions > approval.approved_amount:
        await db.rollback()
        raise RefundEligibilityError("Requested sessions exceed support-approved amount.")

    pack = (
        await db.execute(
            select(PrepaidSessionPack)
            .where(
                PrepaidSessionPack.id == pack_id,
                PrepaidSessionPack.organization_id == organization_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if pack is None or pack.organization_id != organization_id:
        await db.rollback()
        raise BillingLifecycleTenantError("Prepaid session pack not found for organization.")

    if approval.status == "applied":
        await db.commit()
        return SessionPackRefundResult(
            pack_id=pack.id,
            refunded_sessions=0,
            remaining_sessions=max(0, pack.granted_sessions - pack.consumed_sessions),
            pack_status=pack.status,
            already_applied=True,
        )

    if pack.status == "voided":
        await db.rollback()
        raise RefundEligibilityError("Session pack is already voided/unavailable.")

    unused = max(0, pack.granted_sessions - pack.consumed_sessions)
    if requested_sessions > unused:
        await db.rollback()
        raise RefundEligibilityError(
            "Requested session refund exceeds unused balance; consumed sessions are non-refundable."
        )

    if requested_sessions == unused:
        # Preserve original granted_sessions provenance on full unused refund; mark voided.
        pack.status = "voided"
        remaining_after = 0
    else:
        pack.granted_sessions -= requested_sessions
        remaining_after = max(0, pack.granted_sessions - pack.consumed_sessions)
    approval.status = "applied"
    await db.commit()

    return SessionPackRefundResult(
        pack_id=pack.id,
        refunded_sessions=requested_sessions,
        remaining_sessions=remaining_after,
        pack_status=pack.status,
    )


async def open_payment_dispute(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    subscription_id: uuid.UUID,
    provider: str,
    provider_dispute_id: str,
    environment: str,
    reason: str,
    idempotency_key: str,
    purchased_credit_accounts: list[CreditAccountRecord] | None = None,
    commit: bool = True,
) -> BillingDispute:
    """Open an unresolved payment dispute using authoritative persisted frozen balances.

    Derives `frozen_sessions` directly from active `PrepaidSessionPack` rows and
    `frozen_credit_micros` from verified `purchased_credit_accounts` snapshots
    (never trusts arbitrary caller-supplied integers).
    """
    clean_env = (environment or "").strip().lower()
    if clean_env not in ("test", "live"):
        raise BillingLifecycleValidationError("environment must be 'test' or 'live'.")
    clean_reason = _require_non_empty(reason, "reason")
    clean_idem = _require_non_empty(idempotency_key, "idempotency_key")
    clean_ref = _require_non_empty(provider_dispute_id, "provider_dispute_id")

    existing = (
        await db.execute(
            select(BillingDispute).where(
                BillingDispute.organization_id == organization_id,
                BillingDispute.idempotency_key == clean_idem,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    sub = (
        await db.execute(
            select(Subscription)
            .where(
                Subscription.id == subscription_id,
                Subscription.organization_id == organization_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if sub is None or sub.organization_id != organization_id:
        if commit:
            await db.rollback()
        raise BillingLifecycleTenantError("Subscription not found for organization.")
    if (getattr(sub, "environment", "") or "").strip().lower() != clean_env:
        if commit:
            await db.rollback()
        raise BillingLifecycleTenantError("Environment mismatch on dispute creation.")

    # Derive authoritative frozen prepaid session balance from DB (never caller-supplied).
    packs = (
        await db.execute(
            select(PrepaidSessionPack).where(
                PrepaidSessionPack.organization_id == organization_id,
                PrepaidSessionPack.status == "active",
            )
        )
    ).scalars().all()
    derived_frozen_sessions = sum(max(0, p.granted_sessions - p.consumed_sessions) for p in packs)

    # Derive authoritative frozen purchased credit balance from verified snapshots scoped to org.
    derived_frozen_credits = 0
    if purchased_credit_accounts:
        for acct in purchased_credit_accounts:
            if (
                acct.organization_id == organization_id
                and acct.pool_type == "purchased"
                and acct.status in ("active", "closing")
            ):
                derived_frozen_credits += max(0, acct.available_credits)

    sub.dispute_frozen = True
    sub.dispute_status = "open"

    dispute = BillingDispute(
        id=uuid.uuid4(),
        organization_id=organization_id,
        subscription_id=subscription_id,
        provider=(provider or "").strip().lower(),
        provider_dispute_id=clean_ref,
        environment=clean_env,
        status="open",
        reason=clean_reason,
        frozen_credit_micros=derived_frozen_credits,
        frozen_sessions=derived_frozen_sessions,
        idempotency_key=clean_idem,
    )
    db.add(dispute)
    if commit:
        await db.commit()
        await db.refresh(dispute)
    else:
        await db.flush()
    return dispute


async def resolve_payment_dispute(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    dispute_id: uuid.UUID,
    outcome: Literal["won", "lost"],
    commit: bool = True,
) -> BillingDispute:
    """Resolve an open dispute without resurrecting independently restricted subscriptions.

    - `won`: clears `dispute_frozen` and records `'won'`. Never overrides an
      independent restriction (`canceled`, `unpaid`, `incomplete_expired`, `paused`,
      or expired period).
    - `lost`: revokes paid access permanently while preserving all audit records.
    """
    if outcome not in ("won", "lost"):
        raise DisputeError("outcome must be 'won' or 'lost'.")

    dispute = (
        await db.execute(
            select(BillingDispute)
            .where(
                BillingDispute.id == dispute_id,
                BillingDispute.organization_id == organization_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if dispute is None:
        raise BillingLifecycleTenantError("Dispute not found for organization.")
    if dispute.status != "open":
        if commit:
            await db.commit()
        else:
            await db.flush()
        return dispute

    pair = (
        await db.execute(
            select(Subscription, func.clock_timestamp())
            .where(
                Subscription.id == dispute.subscription_id,
                Subscription.organization_id == organization_id,
            )
            .with_for_update()
        )
    ).one()
    sub, db_now = pair
    now_utc = _ensure_utc(db_now)

    dispute.status = outcome
    dispute.resolved_at = now_utc
    sub.dispute_status = outcome
    sub.dispute_frozen = False

    if outcome == "lost":
        sub.status = SubscriptionStatus.canceled
        sub.canceled_at = sub.canceled_at or now_utc
        sub.inactive_since = sub.inactive_since or now_utc
        sub.pending_plan_tier = None
        sub.pending_plan_effective_at = None

    if commit:
        await db.commit()
        await db.refresh(dispute)
    else:
        await db.flush()
    return dispute


async def is_organization_dispute_frozen(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    environment: str | None = None,
) -> bool:
    """Authoritative DB check for any unresolved payment dispute on an organization.

    Checks BOTH `subscriptions.dispute_frozen = true` AND any open
    `billing_disputes.status = 'open'` row so callers never rely on untrusted
    caller-supplied booleans.
    """
    sub_stmt = select(Subscription.id).where(
        Subscription.organization_id == organization_id,
        Subscription.dispute_frozen == True,
    )
    disp_stmt = select(BillingDispute.id).where(
        BillingDispute.organization_id == organization_id,
        BillingDispute.status == "open",
    )
    if environment is not None:
        clean_env = environment.strip().lower()
        sub_stmt = sub_stmt.where(Subscription.environment == clean_env)
        disp_stmt = disp_stmt.where(BillingDispute.environment == clean_env)

    sub_hit = (await db.execute(sub_stmt.limit(1))).scalar_one_or_none()
    if sub_hit is not None:
        return True
    disp_hit = (await db.execute(disp_stmt.limit(1))).scalar_one_or_none()
    return disp_hit is not None
