"""Payment-independent billing lifecycle foundation (Stage F.5.2).

Normalizes approved subscription activation and renewal operations without
coupling to Razorpay, Stripe, live APIs, or unapproved commercial policies.

Approved invariants enforced:
- Customer-facing Aptlyst Credits scale: 1 Credit = 1,000,000 micro-credits.
- Approved included renewal grants:
    - Starter: 1,000 credits (1,000,000,000 micro-credits)
    - Growth:  2,500 credits (2,500,000,000 micro-credits)
    - Agency:  5,000 credits (5,000,000,000 micro-credits)
- Unused `included` credits do NOT roll over: renewal expires prior period
  `included` accounts via `billing_ledger.expire_credit_account` before
  provisioning/granting the new period's account.
- Monthly `SessionAllowance` rows are provisioned ONLY when an explicit
  `approved_monthly_sessions` integer is provided (no invented quotas).
- All credit mutations go strictly through `CreditLedgerRPCClient`
  (preserving append-only ledger, advisory locks, and HMAC auth).
- Excluded events (cancellations, refunds, payment failures, top-ups,
  reactivation, 10-day expiry sweeps) fail closed as `unsupported_excluded`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import enum
from typing import Any, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.billing import OrganizationBillingPeriod
from app.models.runtime_config_and_sessions import SessionAllowance
from app.models.subscription import Subscription
from app.services.billing.credit_conversion import (
    AGENCY_INCLUDED_CREDITS,
    GROWTH_INCLUDED_CREDITS,
    MICRO_CREDITS_PER_CREDIT,
    STARTER_INCLUDED_CREDITS,
)
from app.services.billing.credit_ledger.client import CreditLedgerRPCClient
from app.services.billing.credit_ledger.contract import (
    CreditAccountRecord,
    CreditLedgerEntryRecord,
    CreditLifecycleEventRecord,
    VerifiedTenantContext,
)

INCLUDED_POOL_TYPE: str = "included"

APPROVED_PLAN_INCLUDED_MICRO_CREDITS: dict[str, int] = {
    "starter": STARTER_INCLUDED_CREDITS * MICRO_CREDITS_PER_CREDIT,
    "growth": GROWTH_INCLUDED_CREDITS * MICRO_CREDITS_PER_CREDIT,
    "agency": AGENCY_INCLUDED_CREDITS * MICRO_CREDITS_PER_CREDIT,
}


class BillingLifecycleError(Exception):
    """Base sanitized error for payment-independent billing lifecycle operations."""


class BillingLifecycleTenantError(BillingLifecycleError):
    """Raised when tenant, subscription, billing period, or environment provenance mismatches."""


class BillingLifecycleValidationError(BillingLifecycleError):
    """Raised when event inputs or persisted state fail lifecycle preconditions."""


class InternalBillingEventType(str, enum.Enum):
    SUBSCRIPTION_ACTIVATED = "subscription_activated"
    SUBSCRIPTION_RENEWED = "subscription_renewed"
    SUBSCRIPTION_PAYMENT_FAILED = "subscription_payment_failed"
    PAYMENT_SUCCEEDED = "payment_succeeded"
    PAYMENT_FAILED = "payment_failed"
    SUBSCRIPTION_CANCELED = "subscription_canceled"
    SUBSCRIPTION_EXPIRED = "subscription_expired"
    SUBSCRIPTION_REACTIVATED = "subscription_reactivated"
    TOP_UP_PURCHASED = "top_up_purchased"
    SESSION_PACK_PURCHASED = "session_pack_purchased"


_SUBSCRIPTION_TRANSITION_EVENTS: frozenset[InternalBillingEventType] = frozenset(
    {
        InternalBillingEventType.SUBSCRIPTION_PAYMENT_FAILED,
        InternalBillingEventType.SUBSCRIPTION_CANCELED,
        InternalBillingEventType.SUBSCRIPTION_EXPIRED,
        InternalBillingEventType.SUBSCRIPTION_REACTIVATED,
    }
)

_SUPPORTED_MUTATING_EVENTS: frozenset[InternalBillingEventType] = (
    frozenset(
        {
            InternalBillingEventType.SUBSCRIPTION_ACTIVATED,
            InternalBillingEventType.SUBSCRIPTION_RENEWED,
            InternalBillingEventType.TOP_UP_PURCHASED,
            InternalBillingEventType.SESSION_PACK_PURCHASED,
        }
    )
    | _SUBSCRIPTION_TRANSITION_EVENTS
)


class InternalBillingEvent(BaseModel):
    """Validated, payment-provider-independent internal billing event."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    event_id: uuid.UUID
    event_type: InternalBillingEventType
    organization_id: uuid.UUID
    subscription_id: uuid.UUID
    billing_period_id: uuid.UUID
    previous_billing_period_id: uuid.UUID | None = None
    plan_tier: Literal["starter", "growth", "agency"]
    environment: Literal["test", "live"]
    effective_at: datetime
    idempotency_key: str = Field(..., min_length=1, max_length=96)
    source_reference: str = Field(..., min_length=1, max_length=128)
    actor_user_id: uuid.UUID
    approved_monthly_sessions: int | None = None
    top_up_micro_credits: int | None = None
    session_pack_quantity: int | None = None
    session_pack_purchase_reference: str | None = None
    audit_metadata: dict[str, str | int | bool | None] = Field(default_factory=dict)

    @field_validator("effective_at")
    @classmethod
    def _require_tz_aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None or v.utcoffset() is None:
            raise ValueError("effective_at must be timezone-aware (UTC).")
        return v.astimezone(timezone.utc)

    @field_validator("idempotency_key", "source_reference")
    @classmethod
    def _strip_non_empty(cls, v: str) -> str:
        clean = v.strip()
        if not clean:
            raise ValueError("Field must be non-empty after stripping whitespace.")
        return clean

    @field_validator("approved_monthly_sessions", mode="before")
    @classmethod
    def _validate_sessions(cls, v: Any) -> int | None:
        if v is None:
            return None
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise ValueError("approved_monthly_sessions must be a non-negative integer or None.")
        return v

    @field_validator("session_pack_quantity", mode="before")
    @classmethod
    def _validate_session_pack_quantity(cls, v: Any) -> int | None:
        if v is None:
            return None
        if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
            raise ValueError("session_pack_quantity must be a positive integer or None.")
        return v

    @field_validator("session_pack_purchase_reference")
    @classmethod
    def _validate_session_pack_ref(cls, v: str | None) -> str | None:
        if v is None:
            return None
        clean = v.strip()
        if not clean or len(clean) > 128:
            raise ValueError("session_pack_purchase_reference must be 1..128 non-whitespace chars.")
        return clean

    @field_validator("top_up_micro_credits", mode="before")
    @classmethod
    def _validate_top_up_micros(cls, v: Any) -> int | None:
        if v is None:
            return None
        from app.services.billing.credit_conversion import MAX_MICRO_CREDITS

        if isinstance(v, bool) or not isinstance(v, int) or v <= 0 or v > MAX_MICRO_CREDITS:
            raise ValueError(
                "top_up_micro_credits must be a positive integer within ledger limits or None."
            )
        return v


@dataclass(frozen=True)
class BillingLifecycleResult:
    event_id: uuid.UUID
    event_type: InternalBillingEventType
    status: Literal["applied", "unsupported_excluded"]
    organization_id: uuid.UUID
    subscription_id: uuid.UUID
    billing_period_id: uuid.UUID
    credits_granted_micros: int = 0
    included_account: CreditAccountRecord | None = None
    renewal_ledger_entry: CreditLedgerEntryRecord | None = None
    expired_previous_events: tuple[CreditLifecycleEventRecord, ...] = ()
    session_allowance: SessionAllowance | None = None
    session_allowance_created: bool = False
    message: str = ""


def get_approved_included_micro_credits(plan_tier: str) -> int:
    """Return the approved included micro-credit grant for a paid plan tier."""
    key = (plan_tier or "").strip().lower()
    if key not in APPROVED_PLAN_INCLUDED_MICRO_CREDITS:
        raise BillingLifecycleValidationError(
            f"No approved included credit grant exists for plan_tier '{plan_tier}'."
        )
    return APPROVED_PLAN_INCLUDED_MICRO_CREDITS[key]


def _make_ledger_key(prefix: str, base_key: str, suffix: str) -> str:
    key = f"{prefix}:{base_key}:{suffix}"
    if len(key) > 128:
        raise BillingLifecycleValidationError(
            f"Derived ledger idempotency key exceeds 128 characters ({len(key)})."
        )
    return key


async def _ensure_session_allowance(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    billing_period_id: uuid.UUID,
    granted_sessions: int,
) -> tuple[SessionAllowance, bool]:
    """Idempotently provision a monthly `SessionAllowance` row (no duplicate grants)."""
    existing = (
        await db.execute(
            select(SessionAllowance).where(
                SessionAllowance.organization_id == organization_id,
                SessionAllowance.billing_period_id == billing_period_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing, False

    row = SessionAllowance(
        id=uuid.uuid4(),
        organization_id=organization_id,
        billing_period_id=billing_period_id,
        granted_sessions=granted_sessions,
        consumed_sessions=0,
        status="active",
    )
    db.add(row)
    try:
        await db.commit()
        await db.refresh(row)
        return row, True
    except IntegrityError:
        await db.rollback()
        winner = (
            await db.execute(
                select(SessionAllowance).where(
                    SessionAllowance.organization_id == organization_id,
                    SessionAllowance.billing_period_id == billing_period_id,
                )
            )
        ).scalar_one_or_none()
        if winner is None:
            raise
        return winner, False


async def process_internal_billing_event(
    db: AsyncSession,
    *,
    event: InternalBillingEvent,
    tenant: VerifiedTenantContext,
    credit_client: CreditLedgerRPCClient,
    billing_db: AsyncSession | None = None,
    session_pack_auth_token: str | None = None,
) -> BillingLifecycleResult:
    """Validate and execute one payment-independent internal billing event.

    Uses only existing `billing_ledger.*` RPCs for credit operations and keeps
    all RPC calls outside local SQLAlchemy row locks.
    """
    if event.organization_id != tenant.organization_id:
        raise BillingLifecycleTenantError(
            "Event organization_id does not match verified tenant context."
        )

    if event.event_type not in _SUPPORTED_MUTATING_EVENTS:
        return BillingLifecycleResult(
            event_id=event.event_id,
            event_type=event.event_type,
            status="unsupported_excluded",
            organization_id=event.organization_id,
            subscription_id=event.subscription_id,
            billing_period_id=event.billing_period_id,
            message=f"Event type '{event.event_type.value}' is excluded from Stage F.5.2.",
        )

    if event.event_type == InternalBillingEventType.SESSION_PACK_PURCHASED:
        from app.services.billing.session_packs import grant_prepaid_session_pack_purchase

        if event.session_pack_quantity is None or event.session_pack_purchase_reference is None:
            raise BillingLifecycleValidationError(
                "session_pack_quantity and session_pack_purchase_reference are required for session_pack_purchased."
            )
        if billing_db is None or not session_pack_auth_token:
            raise BillingLifecycleValidationError(
                "billing_db and HMAC session_pack_auth_token are required for session_pack_purchased."
            )
        pack_ev = await grant_prepaid_session_pack_purchase(
            db,
            billing_db=billing_db,
            tenant=tenant,
            subscription_id=event.subscription_id,
            billing_period_id=event.billing_period_id,
            environment=event.environment,
            granted_sessions=event.session_pack_quantity,
            purchase_reference=event.session_pack_purchase_reference,
            idempotency_key=event.idempotency_key,
            actor_user_id=event.actor_user_id,
            auth_token=session_pack_auth_token,
        )
        return BillingLifecycleResult(
            event_id=event.event_id,
            event_type=event.event_type,
            status="applied",
            organization_id=tenant.organization_id,
            subscription_id=event.subscription_id,
            billing_period_id=event.billing_period_id,
            message=f"Prepaid session pack granted (pack_id={pack_ev.pack_id}, sessions={pack_ev.granted_sessions}).",
        )

    if event.event_type == InternalBillingEventType.TOP_UP_PURCHASED:
        from app.services.billing.purchased_credits import grant_purchased_top_up

        return await grant_purchased_top_up(
            db,
            event=event,
            tenant=tenant,
            credit_client=credit_client,
        )

    if event.event_type in _SUBSCRIPTION_TRANSITION_EVENTS:
        from app.services.billing.subscription_transitions import (
            SubscriptionTransitionTenantError,
            apply_subscription_canceled,
            apply_subscription_expired,
            apply_subscription_payment_failed,
            apply_subscription_reactivated,
        )

        handler_map = {
            InternalBillingEventType.SUBSCRIPTION_PAYMENT_FAILED: apply_subscription_payment_failed,
            InternalBillingEventType.SUBSCRIPTION_CANCELED: apply_subscription_canceled,
            InternalBillingEventType.SUBSCRIPTION_EXPIRED: apply_subscription_expired,
            InternalBillingEventType.SUBSCRIPTION_REACTIVATED: apply_subscription_reactivated,
        }
        try:
            tr = await handler_map[event.event_type](
                db,
                subscription_id=event.subscription_id,
                organization_id=tenant.organization_id,
                environment=event.environment,
                effective_at=event.effective_at,
            )
        except SubscriptionTransitionTenantError as exc:
            raise BillingLifecycleTenantError(str(exc)) from exc
        return BillingLifecycleResult(
            event_id=event.event_id,
            event_type=event.event_type,
            status="applied",
            organization_id=tenant.organization_id,
            subscription_id=event.subscription_id,
            billing_period_id=event.billing_period_id,
            message=f"Subscription transition: {tr.action}",
        )

    # 1. Validate authoritative persisted Subscription provenance (short read, no lock held across RPCs)
    sub = (
        await db.execute(
            select(Subscription).where(
                Subscription.id == event.subscription_id,
                Subscription.organization_id == tenant.organization_id,
            )
        )
    ).scalar_one_or_none()
    if sub is None or sub.organization_id != tenant.organization_id:
        raise BillingLifecycleTenantError(
            "Subscription not found for verified organization."
        )
    sub_env = (getattr(sub, "environment", "") or "").strip().lower()
    if sub_env != event.environment:
        raise BillingLifecycleTenantError(
            "Event environment does not match persisted subscription environment."
        )
    sub_plan = (getattr(sub, "plan_tier", "") or "").strip().lower()
    if sub_plan != event.plan_tier:
        raise BillingLifecycleValidationError(
            "Event plan_tier does not match persisted subscription plan_tier."
        )

    # 2. Validate authoritative target OrganizationBillingPeriod
    period = (
        await db.execute(
            select(OrganizationBillingPeriod).where(
                OrganizationBillingPeriod.id == event.billing_period_id,
                OrganizationBillingPeriod.organization_id == tenant.organization_id,
            )
        )
    ).scalar_one_or_none()
    if period is None or period.organization_id != tenant.organization_id:
        raise BillingLifecycleTenantError(
            "Billing period not found for verified organization."
        )
    if period.subscription_id is not None and period.subscription_id != sub.id:
        raise BillingLifecycleValidationError(
            "Billing period does not belong to the referenced subscription."
        )

    # End local read transaction before making credit-ledger RPC calls
    await db.rollback()

    grant_micros = get_approved_included_micro_credits(event.plan_tier)

    # 3. On renewal, expire unused `included` credits from previous period (no rollover)
    expired_events: list[CreditLifecycleEventRecord] = []
    if (
        event.event_type == InternalBillingEventType.SUBSCRIPTION_RENEWED
        and event.previous_billing_period_id is not None
        and event.previous_billing_period_id != event.billing_period_id
    ):
        prev_accounts = await credit_client.list_credit_accounts(
            tenant=tenant,
            billing_period_id=event.previous_billing_period_id,
            pool_type=INCLUDED_POOL_TYPE,
            limit=100,
            offset=0,
        )
        for acct in prev_accounts:
            if (
                acct.organization_id == tenant.organization_id
                and acct.pool_type == INCLUDED_POOL_TYPE
                and acct.status == "active"
            ):
                exp_ev = await credit_client.expire_credit_account(
                    tenant=tenant,
                    credit_account_id=acct.id,
                    billing_period_id=event.previous_billing_period_id,
                    pool_type=INCLUDED_POOL_TYPE,
                    idempotency_key=_make_ledger_key(
                        "exp", event.idempotency_key, acct.id.hex[:12]
                    ),
                    actor_user_id=event.actor_user_id,
                )
                expired_events.append(exp_ev)

    # 4. Provision new period's `included` credit account & grant exact approved amount
    prov_key = _make_ledger_key("prov", event.idempotency_key, INCLUDED_POOL_TYPE)
    included_acct = await credit_client.provision_credit_account(
        tenant=tenant,
        billing_period_id=event.billing_period_id,
        pool_type=INCLUDED_POOL_TYPE,
        idempotency_key=prov_key,
        actor_user_id=event.actor_user_id,
    )

    grant_key = _make_ledger_key("grant", event.idempotency_key, INCLUDED_POOL_TYPE)
    reason = f"{event.event_type.value}:{event.plan_tier}:{event.source_reference}"[:128]
    renewal_entry = await credit_client.grant_renewal_credits(
        tenant=tenant,
        credit_account_id=included_acct.id,
        billing_period_id=event.billing_period_id,
        pool_type=INCLUDED_POOL_TYPE,
        amount_credits=grant_micros,
        idempotency_key=grant_key,
        reason=reason,
        actor_user_id=event.actor_user_id,
    )

    # 5. Provision monthly SessionAllowance ONLY when explicitly supplied and approved
    session_allowance: SessionAllowance | None = None
    session_created = False
    if event.approved_monthly_sessions is not None:
        session_allowance, session_created = await _ensure_session_allowance(
            db,
            organization_id=tenant.organization_id,
            billing_period_id=event.billing_period_id,
            granted_sessions=event.approved_monthly_sessions,
        )

    return BillingLifecycleResult(
        event_id=event.event_id,
        event_type=event.event_type,
        status="applied",
        organization_id=tenant.organization_id,
        subscription_id=event.subscription_id,
        billing_period_id=event.billing_period_id,
        credits_granted_micros=grant_micros,
        included_account=included_acct,
        renewal_ledger_entry=renewal_entry,
        expired_previous_events=tuple(expired_events),
        session_allowance=session_allowance,
        session_allowance_created=session_created,
        message="Billing lifecycle event applied.",
    )
