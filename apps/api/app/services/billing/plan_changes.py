"""Payment-independent subscription plan-change service (Stage F.6.3).

Approved commercial policies enforced:
- Immediate upgrades require verified `payment_confirmed=True` BEFORE changing
  any entitlement.
- Upgrades grant ONLY the difference between old and new plan included credits
  (e.g., Starter 1,000 -> Growth 2,500 = 1,500 additional credits). Never grants
  the full new monthly allowance a second time.
- Upgrades preserve the existing billing period and renewal date.
- Upgrades increase `SessionAllowance.granted_sessions` ONLY by an explicit
  approved `session_allowance_delta` (never invents quotas).
- No Aptlyst-side proration calculation is implemented (intended policy relies
  on verified Razorpay-calculated proration in a future stage).
- Downgrades are scheduled strictly for the end of the current paid period:
  higher-tier benefits remain active until renewal, with ZERO mid-cycle credit
  clawback. At next successful renewal, lower-tier entitlements apply.
- Existing published chatbots remain live even when exceeding a lower plan's
  limit; publishing ADDITIONAL chatbots is blocked while at or above the limit.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.billing import OrganizationBillingPeriod
from app.models.chatbot import Chatbot, ChatbotStatus
from app.models.runtime_config_and_sessions import SessionAllowance
from app.models.subscription import Subscription, SubscriptionStatus
from app.services.billing.credit_ledger.client import CreditLedgerRPCClient
from app.services.billing.credit_ledger.contract import (
    CreditLedgerEntryRecord,
    VerifiedTenantContext,
)
from app.services.billing.lifecycle_service import (
    APPROVED_PLAN_INCLUDED_MICRO_CREDITS,
    BillingLifecycleTenantError,
    BillingLifecycleValidationError,
    INCLUDED_POOL_TYPE,
    _make_ledger_key,
    get_approved_included_micro_credits,
)

PLAN_TIER_ORDER: dict[str, int] = {
    "starter": 1,
    "growth": 2,
    "agency": 3,
}


class PlanChangeError(Exception):
    """Base sanitized error for subscription plan-change operations."""


class PlanChangePaymentRequiredError(PlanChangeError):
    """Raised when attempting an upgrade without confirmed payment."""


class PlanChangeLimitExceededError(PlanChangeError):
    """Raised when publishing an additional chatbot exceeds the plan limit."""


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_paid_tier(plan_tier: str) -> str:
    clean = (plan_tier or "").strip().lower()
    if clean not in PLAN_TIER_ORDER:
        raise BillingLifecycleValidationError(
            f"Unsupported paid plan tier '{plan_tier}'."
        )
    return clean


def compute_upgrade_credit_difference_micros(old_tier: str, new_tier: str) -> int:
    """Return exact positive micro-credit delta for an upgrade (e.g. Starter -> Growth = 1,500 credits)."""
    old_clean = _normalize_paid_tier(old_tier)
    new_clean = _normalize_paid_tier(new_tier)
    if PLAN_TIER_ORDER[new_clean] <= PLAN_TIER_ORDER[old_clean]:
        raise BillingLifecycleValidationError(
            f"'{new_clean}' is not an upgrade from '{old_clean}'."
        )
    diff = get_approved_included_micro_credits(new_clean) - get_approved_included_micro_credits(old_clean)
    if diff <= 0:
        raise BillingLifecycleValidationError("Computed upgrade credit difference must be positive.")
    return diff


@dataclass(frozen=True)
class PlanUpgradeResult:
    action: Literal["upgraded", "no_op_idempotent"]
    organization_id: uuid.UUID
    subscription_id: uuid.UUID
    billing_period_id: uuid.UUID
    old_plan_tier: str
    new_plan_tier: str
    credit_delta_micros: int
    session_delta_applied: int
    preserved_period_end: datetime | None
    grant_ledger_entry: CreditLedgerEntryRecord | None = None


@dataclass(frozen=True)
class PlanDowngradeScheduleResult:
    action: Literal["scheduled", "no_op_idempotent"]
    organization_id: uuid.UUID
    subscription_id: uuid.UUID
    current_plan_tier: str
    pending_plan_tier: str
    effective_at: datetime | None


@dataclass(frozen=True)
class ChatbotPublishEligibility:
    allowed: bool
    published_count: int
    plan_limit: int | None
    existing_bots_preserved: bool = True
    reason: str = "allowed"


async def apply_immediate_upgrade(
    db: AsyncSession,
    *,
    tenant: VerifiedTenantContext,
    subscription_id: uuid.UUID,
    billing_period_id: uuid.UUID,
    target_plan_tier: str,
    environment: str,
    payment_confirmed: bool,
    idempotency_key: str,
    source_reference: str,
    actor_user_id: uuid.UUID,
    credit_client: CreditLedgerRPCClient,
    session_allowance_delta: int | None = None,
) -> PlanUpgradeResult:
    """Apply an immediate plan upgrade ONLY after verified payment confirmation.

    - Grants strictly the difference in included Aptlyst Credits.
    - Preserves existing billing period dates and renewal date.
    - Never performs Aptlyst-side proration.
    """
    if payment_confirmed is not True:
        raise PlanChangePaymentRequiredError(
            "Verified payment confirmation is required before applying a subscription upgrade."
        )
    new_tier = _normalize_paid_tier(target_plan_tier)
    clean_env = (environment or "").strip().lower()
    if clean_env not in ("test", "live"):
        raise BillingLifecycleValidationError("environment must be 'test' or 'live'.")
    clean_idem = (idempotency_key or "").strip()
    if not clean_idem:
        raise BillingLifecycleValidationError("idempotency_key is required.")
    if session_allowance_delta is not None:
        if isinstance(session_allowance_delta, bool) or not isinstance(session_allowance_delta, int) or session_allowance_delta < 0:
            raise BillingLifecycleValidationError("session_allowance_delta must be a non-negative integer or None.")

    sub = (
        await db.execute(
            select(Subscription)
            .where(
                Subscription.id == subscription_id,
                Subscription.organization_id == tenant.organization_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if sub is None or sub.organization_id != tenant.organization_id:
        raise BillingLifecycleTenantError("Subscription not found for verified organization.")
    if (getattr(sub, "environment", "") or "").strip().lower() != clean_env:
        raise BillingLifecycleTenantError("Environment mismatch on subscription upgrade.")
    if sub.status != SubscriptionStatus.active:
        raise BillingLifecycleValidationError("Active subscription is required for immediate upgrade.")
    if getattr(sub, "dispute_frozen", False):
        raise BillingLifecycleValidationError("Cannot upgrade subscription while a payment dispute is open.")

    old_tier = _normalize_paid_tier(sub.plan_tier)
    if old_tier == new_tier:
        preserved_end = _ensure_utc(sub.current_period_end) if sub.current_period_end else None
        await db.rollback()
        return PlanUpgradeResult(
            action="no_op_idempotent",
            organization_id=tenant.organization_id,
            subscription_id=subscription_id,
            billing_period_id=billing_period_id,
            old_plan_tier=old_tier,
            new_plan_tier=new_tier,
            credit_delta_micros=0,
            session_delta_applied=0,
            preserved_period_end=preserved_end,
        )

    credit_delta = compute_upgrade_credit_difference_micros(old_tier, new_tier)

    period = (
        await db.execute(
            select(OrganizationBillingPeriod)
            .where(
                OrganizationBillingPeriod.id == billing_period_id,
                OrganizationBillingPeriod.organization_id == tenant.organization_id,
                OrganizationBillingPeriod.is_active == True,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if period is None:
        await db.rollback()
        raise BillingLifecycleTenantError("Active billing period not found for organization.")
    if period.subscription_id is not None and period.subscription_id != sub.id:
        await db.rollback()
        raise BillingLifecycleValidationError("Billing period does not belong to subscription.")

    preserved_period_end = _ensure_utc(sub.current_period_end) if sub.current_period_end else None

    # Release local locks BEFORE calling external credit-ledger RPCs.
    await db.rollback()

    prov_key = _make_ledger_key("prov", clean_idem, INCLUDED_POOL_TYPE)
    included_acct = await credit_client.provision_credit_account(
        tenant=tenant,
        billing_period_id=billing_period_id,
        pool_type=INCLUDED_POOL_TYPE,
        idempotency_key=prov_key,
        actor_user_id=actor_user_id,
    )

    grant_key = _make_ledger_key("upg", clean_idem, INCLUDED_POOL_TYPE)
    reason = f"upgrade:{old_tier}_to_{new_tier}:{source_reference}"[:128]
    grant_entry = await credit_client.grant_renewal_credits(
        tenant=tenant,
        credit_account_id=included_acct.id,
        billing_period_id=billing_period_id,
        pool_type=INCLUDED_POOL_TYPE,
        amount_credits=credit_delta,
        idempotency_key=grant_key,
        reason=reason,
        actor_user_id=actor_user_id,
    )

    # Commit updated plan tier & optional approved session allowance diff (preserving renewal date!)
    sub_u = (
        await db.execute(
            select(Subscription)
            .where(Subscription.id == subscription_id, Subscription.organization_id == tenant.organization_id)
            .with_for_update()
        )
    ).scalar_one()
    sub_u.plan_tier = new_tier
    sub_u.pending_plan_tier = None
    sub_u.pending_plan_effective_at = None

    period_u = (
        await db.execute(
            select(OrganizationBillingPeriod)
            .where(
                OrganizationBillingPeriod.id == billing_period_id,
                OrganizationBillingPeriod.organization_id == tenant.organization_id,
            )
            .with_for_update()
        )
    ).scalar_one()
    period_u.plan_tier = new_tier

    applied_sessions = 0
    if session_allowance_delta is not None and session_allowance_delta > 0:
        allowance = (
            await db.execute(
                select(SessionAllowance)
                .where(
                    SessionAllowance.organization_id == tenant.organization_id,
                    SessionAllowance.billing_period_id == billing_period_id,
                    SessionAllowance.status == "active",
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if allowance is not None:
            allowance.granted_sessions += session_allowance_delta
            applied_sessions = session_allowance_delta

    await db.commit()
    return PlanUpgradeResult(
        action="upgraded",
        organization_id=tenant.organization_id,
        subscription_id=subscription_id,
        billing_period_id=billing_period_id,
        old_plan_tier=old_tier,
        new_plan_tier=new_tier,
        credit_delta_micros=credit_delta,
        session_delta_applied=applied_sessions,
        preserved_period_end=preserved_period_end,
        grant_ledger_entry=grant_entry,
    )


async def schedule_period_end_downgrade(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    subscription_id: uuid.UUID,
    target_plan_tier: str,
    environment: str,
) -> PlanDowngradeScheduleResult:
    """Schedule a downgrade to take effect at the end of the current paid period.

    Higher-tier benefits remain active until renewal with ZERO mid-cycle credit clawback.
    """
    new_tier = _normalize_paid_tier(target_plan_tier)
    clean_env = (environment or "").strip().lower()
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
        raise BillingLifecycleTenantError("Subscription not found for organization.")
    if (getattr(sub, "environment", "") or "").strip().lower() != clean_env:
        raise BillingLifecycleTenantError("Environment mismatch on downgrade scheduling.")
    if sub.status != SubscriptionStatus.active:
        raise BillingLifecycleValidationError("Active subscription is required to schedule a downgrade.")

    old_tier = _normalize_paid_tier(sub.plan_tier)
    if PLAN_TIER_ORDER[new_tier] >= PLAN_TIER_ORDER[old_tier]:
        raise BillingLifecycleValidationError(
            f"'{new_tier}' is not a downgrade from '{old_tier}'."
        )

    effective_at = _ensure_utc(sub.current_period_end) if sub.current_period_end else None
    if sub.pending_plan_tier == new_tier and sub.pending_plan_effective_at == effective_at:
        await db.commit()
        return PlanDowngradeScheduleResult(
            action="no_op_idempotent",
            organization_id=organization_id,
            subscription_id=subscription_id,
            current_plan_tier=old_tier,
            pending_plan_tier=new_tier,
            effective_at=effective_at,
        )

    sub.pending_plan_tier = new_tier
    sub.pending_plan_effective_at = effective_at
    await db.commit()
    return PlanDowngradeScheduleResult(
        action="scheduled",
        organization_id=organization_id,
        subscription_id=subscription_id,
        current_plan_tier=old_tier,
        pending_plan_tier=new_tier,
        effective_at=effective_at,
    )


async def apply_scheduled_downgrade_at_renewal(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    subscription_id: uuid.UUID,
    environment: str,
) -> str:
    """Apply any scheduled downgrade at renewal time and return the effective plan tier."""
    clean_env = (environment or "").strip().lower()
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
        raise BillingLifecycleTenantError("Subscription not found for organization.")
    if (getattr(sub, "environment", "") or "").strip().lower() != clean_env:
        raise BillingLifecycleTenantError("Environment mismatch applying scheduled downgrade.")

    if sub.pending_plan_tier:
        sub.plan_tier = _normalize_paid_tier(sub.pending_plan_tier)
        sub.pending_plan_tier = None
        sub.pending_plan_effective_at = None
        await db.flush()
    return sub.plan_tier


async def check_chatbot_publish_eligibility(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    plan_chatbot_limit: int | None,
) -> ChatbotPublishEligibility:
    """Allow existing published chatbots to remain live; block NEW publishes at/above plan limit."""
    published_count = int(
        (
            await db.execute(
                select(func.count(Chatbot.id)).where(
                    Chatbot.organization_id == organization_id,
                    Chatbot.status == ChatbotStatus.active,
                )
            )
        ).scalar_one()
    )
    if plan_chatbot_limit is None:
        return ChatbotPublishEligibility(
            allowed=True,
            published_count=published_count,
            plan_limit=None,
            reason="no_limit_configured",
        )
    if published_count >= plan_chatbot_limit:
        return ChatbotPublishEligibility(
            allowed=False,
            published_count=published_count,
            plan_limit=plan_chatbot_limit,
            existing_bots_preserved=True,
            reason="published_chatbot_limit_reached",
        )
    return ChatbotPublishEligibility(
        allowed=True,
        published_count=published_count,
        plan_limit=plan_chatbot_limit,
        existing_bots_preserved=True,
        reason="allowed",
    )
