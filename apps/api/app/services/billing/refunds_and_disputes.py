"""Payment-independent refunds, support-approval provenance, and disputes (Stage F.6.3).

Approved commercial policies enforced:
- Refunds are NEVER automatic or unconditional: every refund requires an explicit
  support-approved `BillingRefundApproval` record with a genuine non-empty reason
  and approver user ID.
- Subscription full refund: immediately revokes paid access (dashboard becomes
  read-only, data & audit history preserved). Partial refund does NOT auto-cancel.
- Purchased Aptlyst Credit refunds: unused unreserved credits only. Consumed,
  expired, and unresolved reserved credits are non-refundable. Inactive/closed
  accounts are NEVER reopened; shortfalls are durably recorded for reconciliation.
- Prepaid session-pack refunds: unused unreserved sessions only. Consumed/expired/
  unavailable sessions are non-refundable. Fully refunded packs become `voided`.
- Disputes / chargebacks are distinct from normal refunds:
  - Open dispute: restricts paid features (`dispute_frozen=True`), preserves data
    and history, freezes unused purchased credits and prepaid session packs, blocks
    NEW visitor conversations on published chatbots while letting existing active
    conversations finish where operationally safe.
  - Won: restores paid access, unfreezes eligible balances, restores chatbot access.
  - Lost: revokes paid access, preserves all records, never creates negative debt.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.commercial_lifecycle import BillingDispute, BillingRefundApproval
from app.models.runtime_config_and_sessions import PrepaidSessionPack
from app.models.subscription import Subscription, SubscriptionStatus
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
    """Raised when a refund is attempted without explicit support approval."""


class RefundEligibilityError(Exception):
    """Raised when requested refund violates eligibility or reservation rules."""


class DisputeError(Exception):
    """Base error for payment dispute lifecycle operations."""


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _require_non_empty(value: str, field_name: str) -> str:
    clean = (value or "").strip() if isinstance(value, str) else ""
    if not clean:
        raise BillingLifecycleValidationError(f"{field_name} must be non-empty.")
    return clean


async def create_support_refund_approval(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    refund_scope: Literal["subscription", "purchased_credits", "session_pack"],
    target_id: uuid.UUID,
    requested_amount: int,
    approved_amount: int,
    reason: str,
    approved_by_user_id: uuid.UUID,
    idempotency_key: str,
) -> BillingRefundApproval:
    """Persist explicit support-approval provenance for a genuine refund request."""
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
        return existing

    approval = BillingRefundApproval(
        id=uuid.uuid4(),
        organization_id=organization_id,
        refund_scope=refund_scope,
        target_id=target_id,
        requested_amount=requested_amount,
        approved_amount=approved_amount,
        reason=clean_reason,
        approved_by_user_id=approved_by_user_id,
        idempotency_key=clean_idem,
        status="approved",
    )
    db.add(approval)
    await db.commit()
    await db.refresh(approval)
    return approval


async def _load_verified_approval(
    db: AsyncSession,
    *,
    approval_id: uuid.UUID | None,
    organization_id: uuid.UUID,
    expected_scope: str,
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
    return approval


@dataclass(frozen=True)
class CreditRefundEligibility:
    eligible_micro_credits: int
    blocked_by_reservation_micro_credits: int
    non_refundable_consumed_micro_credits: int
    non_refundable_expired_micro_credits: int
    account_status: str


def evaluate_purchased_credit_refund_eligibility(
    account: CreditAccountRecord,
) -> CreditRefundEligibility:
    """Compute exact refundable unused purchased credits (consumed/expired/reserved excluded)."""
    if account.pool_type != "purchased":
        raise RefundEligibilityError("Credit refund eligibility applies only to purchased credit accounts.")
    if account.status == "closed":
        return CreditRefundEligibility(
            eligible_micro_credits=0,
            blocked_by_reservation_micro_credits=account.reserved_credits,
            non_refundable_consumed_micro_credits=account.consumed_credits,
            non_refundable_expired_micro_credits=account.expired_credits,
            account_status=account.status,
        )
    available = max(0, account.available_credits)
    return CreditRefundEligibility(
        eligible_micro_credits=available,
        blocked_by_reservation_micro_credits=account.reserved_credits,
        non_refundable_consumed_micro_credits=account.consumed_credits,
        non_refundable_expired_micro_credits=account.expired_credits,
        account_status=account.status,
    )


@dataclass(frozen=True)
class SubscriptionRefundResult:
    action: Literal["revoked_full_refund", "retained_partial_refund"]
    subscription_id: uuid.UUID
    organization_id: uuid.UUID
    status: SubscriptionStatus
    dashboard_read_only: bool


async def apply_approved_subscription_refund(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    subscription_id: uuid.UUID,
    environment: str,
    approval_id: uuid.UUID | None,
    is_full_refund: bool,
) -> SubscriptionRefundResult:
    """Apply a support-approved subscription refund.

    - Full refund: immediately revokes paid access (read-only dashboard, data preserved).
    - Partial refund: does NOT automatically cancel the subscription.
    """
    approval = await _load_verified_approval(
        db,
        approval_id=approval_id,
        organization_id=organization_id,
        expected_scope="subscription",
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
    """Refund eligible unused purchased credits via `apply_credit_reversal`.

    Blocks immediate refund of reserved credits until in-flight inference resolves.
    Never reopens closed accounts; records shortfalls for reconciliation.
    """
    approval = await _load_verified_approval(
        db,
        approval_id=approval_id,
        organization_id=tenant.organization_id,
        expected_scope="purchased_credits",
    )
    if requested_refund_micros > approval.approved_amount:
        await db.rollback()
        raise RefundEligibilityError("Requested refund exceeds support-approved amount.")

    elig = evaluate_purchased_credit_refund_eligibility(account_snapshot)
    if (
        account_snapshot.status != "closed"
        and elig.blocked_by_reservation_micro_credits > 0
        and requested_refund_micros > elig.eligible_micro_credits
    ):
        await db.rollback()
        raise RefundEligibilityError(
            "Requested refund overlaps active reserved credits; wait for inference resolution."
        )

    reason = approval.reason
    approval.status = "applied"
    await db.commit()

    return await credit_client.apply_credit_reversal(
        tenant=tenant,
        credit_account_id=credit_account_id,
        billing_period_id=billing_period_id,
        pool_type="purchased",
        original_entry_id=original_entry_id,
        requested_amount_credits=requested_refund_micros,
        idempotency_key=idempotency_key,
        reason=reason,
        actor_user_id=actor_user_id,
        approval_id=approval.id,
    )


@dataclass(frozen=True)
class SessionPackRefundResult:
    pack_id: uuid.UUID
    refunded_sessions: int
    remaining_sessions: int
    pack_status: str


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
    frozen_credit_micros: int = 0,
    frozen_sessions: int = 0,
) -> BillingDispute:
    """Open an unresolved payment dispute: restrict paid features & freeze unused balances."""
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
        await db.rollback()
        raise BillingLifecycleTenantError("Subscription not found for organization.")
    if (getattr(sub, "environment", "") or "").strip().lower() != clean_env:
        await db.rollback()
        raise BillingLifecycleTenantError("Environment mismatch on dispute creation.")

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
        frozen_credit_micros=max(0, frozen_credit_micros),
        frozen_sessions=max(0, frozen_sessions),
        idempotency_key=clean_idem,
    )
    db.add(dispute)
    await db.commit()
    await db.refresh(dispute)
    return dispute


async def resolve_payment_dispute(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    dispute_id: uuid.UUID,
    outcome: Literal["won", "lost"],
) -> BillingDispute:
    """Resolve an open dispute:

    - `won`: restores paid access and unfreezes eligible balances.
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
        await db.commit()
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

    await db.commit()
    await db.refresh(dispute)
    return dispute
