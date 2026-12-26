"""Purchased Aptlyst Credit top-up lifecycle service (Stage F.5.5.4B).

Implements the approved commercial rules using existing `billing_ledger.*`
RPCs, `credit_accounts` (`pool_type='purchased'`), and `subscriptions.inactive_since`:
- Purchased top-ups live strictly in the `purchased` pool (`included` before
  `purchased` priority remains in `CreditCoordinator`).
- `top_up_purchased` provisions/grants via deterministic idempotency keys
  (`prov_topup:{key}:purchased`, `grant_topup:{key}:purchased`).
- While a subscription is inactive (`canceled` / `unpaid` / `incomplete_expired`),
  the entitlement resolver blocks new managed Gemini inference so remaining
  purchased credits are inaccessible without destructive balance mutation.
- If the customer reactivates strictly before `inactive_since + 10 days`
  (PostgreSQL `clock_timestamp()`), `apply_subscription_reactivated` clears
  `inactive_since` and pending expiry is cancelled with the untouched remaining
  balance immediately usable again.
- At or after `inactive_since + 10 days`, `expire_inactive_purchased_credits`
  permanently expires all `active` `purchased` accounts via
  `billing_ledger.expire_credit_account` (accounts with active reservations
  move safely to `closing`).

Zero migrations, zero SQL RPC changes, zero Razorpay integration.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.billing import OrganizationBillingPeriod
from app.models.subscription import Subscription, SubscriptionStatus
from app.services.billing.credit_conversion import MAX_MICRO_CREDITS
from app.services.billing.credit_ledger.client import CreditLedgerRPCClient
from app.services.billing.credit_ledger.contract import (
    CreditLifecycleEventRecord,
    VerifiedTenantContext,
)
from app.services.billing.lifecycle_service import (
    BillingLifecycleResult,
    BillingLifecycleTenantError,
    BillingLifecycleValidationError,
    InternalBillingEvent,
    InternalBillingEventType,
    _make_ledger_key,
)
from app.services.billing.subscription_transitions import is_within_past_due_grace

PURCHASED_POOL_TYPE: str = "purchased"
PURCHASED_EXPIRY_DAYS: int = 10
PURCHASED_EXPIRY_WINDOW: timedelta = timedelta(days=PURCHASED_EXPIRY_DAYS)

_INACTIVE_STATUSES: frozenset[SubscriptionStatus] = frozenset(
    {
        SubscriptionStatus.canceled,
        SubscriptionStatus.unpaid,
        SubscriptionStatus.incomplete_expired,
    }
)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_purchased_credit_expiry_due(
    inactive_since: datetime | None,
    db_now: datetime,
) -> bool:
    """Return True iff `db_now >= inactive_since + 10 days`."""
    if inactive_since is None:
        return False
    return _ensure_utc(db_now) >= (_ensure_utc(inactive_since) + PURCHASED_EXPIRY_WINDOW)


@dataclass(frozen=True)
class PurchasedCreditExpiryResult:
    status: Literal[
        "expired",
        "not_inactive",
        "not_yet_expired",
        "no_active_accounts",
    ]
    subscription_id: uuid.UUID
    organization_id: uuid.UUID
    inactive_since: datetime | None
    expiry_at: datetime | None
    db_now: datetime
    expired_events: tuple[CreditLifecycleEventRecord, ...] = ()


async def grant_purchased_top_up(
    db: AsyncSession,
    *,
    event: InternalBillingEvent,
    tenant: VerifiedTenantContext,
    credit_client: CreditLedgerRPCClient,
) -> BillingLifecycleResult:
    """Validate and idempotently grant a purchased Aptlyst Credit top-up."""
    if event.event_type != InternalBillingEventType.TOP_UP_PURCHASED:
        raise BillingLifecycleValidationError(
            "grant_purchased_top_up requires event_type='top_up_purchased'."
        )
    if event.organization_id != tenant.organization_id:
        raise BillingLifecycleTenantError(
            "Event organization_id does not match verified tenant context."
        )

    amount = event.top_up_micro_credits
    if (
        isinstance(amount, bool)
        or not isinstance(amount, int)
        or amount <= 0
        or amount > MAX_MICRO_CREDITS
    ):
        raise BillingLifecycleValidationError(
            "top_up_micro_credits must be a positive integer within ledger limits."
        )

    pair = (
        await db.execute(
            select(Subscription, func.clock_timestamp())
            .where(
                Subscription.id == event.subscription_id,
                Subscription.organization_id == tenant.organization_id,
            )
        )
    ).one_or_none()
    if pair is None:
        raise BillingLifecycleTenantError(
            "Subscription not found for verified organization."
        )
    sub, db_now = pair
    db_now = _ensure_utc(db_now)
    if sub.organization_id != tenant.organization_id:
        raise BillingLifecycleTenantError("Subscription organization mismatch.")
    if (getattr(sub, "environment", "") or "").strip().lower() != event.environment:
        raise BillingLifecycleTenantError(
            "Event environment does not match persisted subscription environment."
        )
    if sub.status == SubscriptionStatus.past_due:
        if not is_within_past_due_grace(sub.past_due_since, db_now):
            raise BillingLifecycleValidationError(
                "Subscription past-due grace period has expired; top-up blocked."
            )
    elif sub.status != SubscriptionStatus.active:
        raise BillingLifecycleValidationError(
            "Active eligible subscription is required for purchased credit top-ups."
        )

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
    if not period.is_active or period.is_blocked:
        raise BillingLifecycleValidationError(
            "Target billing period must be active and unblocked for top-up grants."
        )
    if period.subscription_id is not None and period.subscription_id != sub.id:
        raise BillingLifecycleValidationError(
            "Billing period does not belong to the referenced subscription."
        )

    # Release local read transaction before making credit-ledger RPC calls
    await db.rollback()

    prov_key = _make_ledger_key("prov_topup", event.idempotency_key, PURCHASED_POOL_TYPE)
    purchased_acct = await credit_client.provision_credit_account(
        tenant=tenant,
        billing_period_id=event.billing_period_id,
        pool_type=PURCHASED_POOL_TYPE,
        idempotency_key=prov_key,
        actor_user_id=event.actor_user_id,
    )

    grant_key = _make_ledger_key("grant_topup", event.idempotency_key, PURCHASED_POOL_TYPE)
    reason = f"top_up_purchased:{event.source_reference}"[:128]
    entry = await credit_client.grant_renewal_credits(
        tenant=tenant,
        credit_account_id=purchased_acct.id,
        billing_period_id=event.billing_period_id,
        pool_type=PURCHASED_POOL_TYPE,
        amount_credits=amount,
        idempotency_key=grant_key,
        reason=reason,
        actor_user_id=event.actor_user_id,
    )

    return BillingLifecycleResult(
        event_id=event.event_id,
        event_type=event.event_type,
        status="applied",
        organization_id=tenant.organization_id,
        subscription_id=event.subscription_id,
        billing_period_id=event.billing_period_id,
        credits_granted_micros=amount,
        included_account=purchased_acct,
        renewal_ledger_entry=entry,
        message="Purchased credit top-up applied.",
    )


async def expire_inactive_purchased_credits(
    db: AsyncSession,
    *,
    subscription_id: uuid.UUID,
    organization_id: uuid.UUID,
    environment: str,
    billing_period_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    tenant: VerifiedTenantContext,
    credit_client: CreditLedgerRPCClient,
) -> PurchasedCreditExpiryResult:
    """Permanently expire remaining `purchased` credits once `inactive_since + 10d` passes."""
    if organization_id != tenant.organization_id:
        raise BillingLifecycleTenantError(
            "Organization ID does not match verified tenant context."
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
        raise BillingLifecycleTenantError(
            "Subscription not found for verified organization."
        )
    sub, db_now = pair
    db_now = _ensure_utc(db_now)
    if (getattr(sub, "environment", "") or "").strip().lower() != environment.strip().lower():
        await db.rollback()
        raise BillingLifecycleTenantError(
            "Environment does not match persisted subscription environment."
        )

    sub_status = sub.status
    inactive_since = _ensure_utc(sub.inactive_since) if sub.inactive_since is not None else None
    sub_id = sub.id
    sub_org = sub.organization_id

    if sub_status not in _INACTIVE_STATUSES or inactive_since is None:
        await db.rollback()
        return PurchasedCreditExpiryResult(
            status="not_inactive",
            subscription_id=sub_id,
            organization_id=sub_org,
            inactive_since=inactive_since,
            expiry_at=None,
            db_now=db_now,
        )

    expiry_at = inactive_since + PURCHASED_EXPIRY_WINDOW
    if not is_purchased_credit_expiry_due(inactive_since, db_now):
        await db.rollback()
        return PurchasedCreditExpiryResult(
            status="not_yet_expired",
            subscription_id=sub_id,
            organization_id=sub_org,
            inactive_since=inactive_since,
            expiry_at=expiry_at,
            db_now=db_now,
        )

    # Release local lock before calling credit-ledger RPCs
    await db.rollback()

    accounts = await credit_client.list_credit_accounts(
        tenant=tenant,
        billing_period_id=billing_period_id,
        pool_type=PURCHASED_POOL_TYPE,
        limit=100,
        offset=0,
    )
    expired_events: list[CreditLifecycleEventRecord] = []
    for acct in accounts:
        if (
            acct.organization_id == tenant.organization_id
            and acct.pool_type == PURCHASED_POOL_TYPE
            and acct.status == "active"
        ):
            try:
                ev = await credit_client.expire_inactive_purchased_account(
                    tenant=tenant,
                    subscription_id=sub_id,
                    credit_account_id=acct.id,
                    billing_period_id=billing_period_id,
                    idempotency_key=_make_ledger_key(
                        "exp_topup", sub_id.hex[:12], acct.id.hex[:12]
                    ),
                    actor_user_id=actor_user_id,
                )
            except Exception as exc:
                msg = str(exc).lower()
                if "subscription_not_inactive" in msg:
                    return PurchasedCreditExpiryResult(
                        status="not_inactive",
                        subscription_id=sub_id,
                        organization_id=sub_org,
                        inactive_since=None,
                        expiry_at=None,
                        db_now=db_now,
                    )
                if "purchased_credit_expiry_not_due" in msg:
                    return PurchasedCreditExpiryResult(
                        status="not_yet_expired",
                        subscription_id=sub_id,
                        organization_id=sub_org,
                        inactive_since=inactive_since,
                        expiry_at=expiry_at,
                        db_now=db_now,
                    )
                raise
            expired_events.append(ev)

    return PurchasedCreditExpiryResult(
        status="expired" if expired_events else "no_active_accounts",
        subscription_id=sub_id,
        organization_id=sub_org,
        inactive_since=inactive_since,
        expiry_at=expiry_at,
        db_now=db_now,
        expired_events=tuple(expired_events),
    )


async def sweep_expired_purchased_credits(
    db: AsyncSession,
    *,
    actor_user_id: uuid.UUID,
    credit_client: CreditLedgerRPCClient,
    limit: int = 100,
) -> list[PurchasedCreditExpiryResult | Exception]:
    """Process a bounded batch of inactive subscriptions past the 10-day window.

    Isolates per-subscription failures so one failing org/account never blocks
    unrelated subscriptions from expiring safely.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 500):
        raise BillingLifecycleValidationError("limit must be an integer within 1..500.")

    rows = (
        await db.execute(
            select(
                Subscription.id,
                Subscription.organization_id,
                Subscription.environment,
                OrganizationBillingPeriod.id,
            )
            .join(
                OrganizationBillingPeriod,
                OrganizationBillingPeriod.subscription_id == Subscription.id,
            )
            .where(
                Subscription.status.in_(tuple(_INACTIVE_STATUSES)),
                Subscription.inactive_since.is_not(None),
                Subscription.inactive_since <= func.clock_timestamp() - PURCHASED_EXPIRY_WINDOW,
            )
            .order_by(Subscription.inactive_since.asc(), Subscription.id.asc())
            .limit(limit)
        )
    ).all()
    await db.rollback()

    outcomes: list[PurchasedCreditExpiryResult | Exception] = []
    for sub_id, org_id, env, bp_id in rows:
        try:
            tenant = VerifiedTenantContext(organization_id=org_id, source="system_billing")
            res = await expire_inactive_purchased_credits(
                db,
                subscription_id=sub_id,
                organization_id=org_id,
                environment=env,
                billing_period_id=bp_id,
                actor_user_id=actor_user_id,
                tenant=tenant,
                credit_client=credit_client,
            )
            outcomes.append(res)
        except Exception as exc:
            await db.rollback()
            outcomes.append(exc)
    return outcomes
