"""Authoritative subscription state-transition service (Stage F.5.5.4A).

Implements approved subscription lifecycle rules using existing `Subscription`
columns and PostgreSQL `clock_timestamp()` as the authoritative time source:
- Past-due grace period: exactly 3 days (72 hours).
- Duplicate payment failures NEVER reset or extend `past_due_since`.
- Cancellation schedules `cancel_at_period_end=True` without removing active
  paid access or setting `inactive_since`.
- Expiry transitions to inactive (`status=canceled`) ONLY once the
  authoritative DB clock reaches/passes `current_period_end` or
  `past_due_since + 72h`, setting `inactive_since` exactly once.
- Reactivation restores `active` without creating duplicate billing periods
  or credit grants.

Explicitly excludes purchased-credit top-up expiry/restoration (Stage F.5.5.4B)
and prepaid session-pack purchases (Stage F.5.5.4C).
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

PAST_DUE_GRACE_HOURS: int = 72
PAST_DUE_GRACE_WINDOW: timedelta = timedelta(hours=PAST_DUE_GRACE_HOURS)

_INACTIVE_STATUSES: frozenset[SubscriptionStatus] = frozenset(
    {
        SubscriptionStatus.canceled,
        SubscriptionStatus.unpaid,
        SubscriptionStatus.incomplete_expired,
    }
)


class SubscriptionTransitionError(Exception):
    """Base sanitized error for subscription lifecycle transitions."""


class SubscriptionTransitionTenantError(SubscriptionTransitionError):
    """Raised on missing subscription, tenant mismatch, or environment mismatch."""


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_within_past_due_grace(past_due_since: datetime | None, db_now: datetime) -> bool:
    """Return True iff `db_now` is strictly before `past_due_since + 72 hours`."""
    if past_due_since is None:
        return False
    return _ensure_utc(db_now) < (_ensure_utc(past_due_since) + PAST_DUE_GRACE_WINDOW)


@dataclass(frozen=True)
class SubscriptionTransitionResult:
    action: Literal[
        "transitioned",
        "no_op_idempotent",
        "ignored_stale",
        "ignored_inactive",
        "not_yet_expired",
    ]
    subscription_id: uuid.UUID
    organization_id: uuid.UUID
    status: SubscriptionStatus
    cancel_at_period_end: bool
    past_due_since: datetime | None
    inactive_since: datetime | None
    db_now: datetime


async def _lock_sub_with_db_now(
    db: AsyncSession,
    *,
    subscription_id: uuid.UUID,
    organization_id: uuid.UUID,
    environment: str,
) -> tuple[Subscription, datetime]:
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
        raise SubscriptionTransitionTenantError(
            "Subscription not found for verified organization."
        )
    sub, db_now = pair
    if sub.organization_id != organization_id:
        raise SubscriptionTransitionTenantError(
            "Subscription organization mismatch."
        )
    sub_env = (getattr(sub, "environment", "") or "").strip().lower()
    if sub_env != environment.strip().lower():
        raise SubscriptionTransitionTenantError(
            "Event environment does not match persisted subscription environment."
        )
    return sub, _ensure_utc(db_now)


def _is_stale_event(sub: Subscription, effective_at: datetime) -> bool:
    if sub.last_webhook_event_at is None:
        return False
    return _ensure_utc(effective_at) < _ensure_utc(sub.last_webhook_event_at)


def _snapshot(
    action: Literal[
        "transitioned",
        "no_op_idempotent",
        "ignored_stale",
        "ignored_inactive",
        "not_yet_expired",
    ],
    sub: Subscription,
    db_now: datetime,
) -> SubscriptionTransitionResult:
    return SubscriptionTransitionResult(
        action=action,
        subscription_id=sub.id,
        organization_id=sub.organization_id,
        status=sub.status,
        cancel_at_period_end=bool(sub.cancel_at_period_end),
        past_due_since=sub.past_due_since,
        inactive_since=sub.inactive_since,
        db_now=db_now,
    )


async def apply_subscription_payment_failed(
    db: AsyncSession,
    *,
    subscription_id: uuid.UUID,
    organization_id: uuid.UUID,
    environment: str,
    effective_at: datetime,
) -> SubscriptionTransitionResult:
    """Move an active subscription to `past_due`; never reset `past_due_since`."""
    sub, db_now = await _lock_sub_with_db_now(
        db,
        subscription_id=subscription_id,
        organization_id=organization_id,
        environment=environment,
    )
    if _is_stale_event(sub, effective_at):
        res = _snapshot("ignored_stale", sub, db_now)
        await db.rollback()
        return res
    if sub.status in _INACTIVE_STATUSES:
        res = _snapshot("ignored_inactive", sub, db_now)
        await db.rollback()
        return res
    if sub.status == SubscriptionStatus.past_due:
        # Preserve original grace anchor — duplicate failures never extend grace!
        if sub.past_due_since is None:
            sub.past_due_since = db_now
            sub.last_webhook_event_at = _ensure_utc(effective_at)
            res = _snapshot("transitioned", sub, db_now)
            await db.commit()
            return res
        res = _snapshot("no_op_idempotent", sub, db_now)
        await db.commit()
        return res

    sub.status = SubscriptionStatus.past_due
    sub.past_due_since = sub.past_due_since or db_now
    sub.last_webhook_event_at = _ensure_utc(effective_at)
    res = _snapshot("transitioned", sub, db_now)
    await db.commit()
    return res


async def apply_subscription_canceled(
    db: AsyncSession,
    *,
    subscription_id: uuid.UUID,
    organization_id: uuid.UUID,
    environment: str,
    effective_at: datetime,
) -> SubscriptionTransitionResult:
    """Schedule cancellation at billing-period end without removing paid access."""
    sub, db_now = await _lock_sub_with_db_now(
        db,
        subscription_id=subscription_id,
        organization_id=organization_id,
        environment=environment,
    )
    if _is_stale_event(sub, effective_at):
        res = _snapshot("ignored_stale", sub, db_now)
        await db.rollback()
        return res
    if sub.status in _INACTIVE_STATUSES:
        res = _snapshot("ignored_inactive", sub, db_now)
        await db.rollback()
        return res
    if sub.cancel_at_period_end is True:
        res = _snapshot("no_op_idempotent", sub, db_now)
        await db.commit()
        return res

    sub.cancel_at_period_end = True
    sub.canceled_at = sub.canceled_at or db_now
    sub.last_webhook_event_at = _ensure_utc(effective_at)
    res = _snapshot("transitioned", sub, db_now)
    await db.commit()
    return res


async def apply_subscription_expired(
    db: AsyncSession,
    *,
    subscription_id: uuid.UUID,
    organization_id: uuid.UUID,
    environment: str,
    effective_at: datetime,
) -> SubscriptionTransitionResult:
    """Transition an ended/grace-expired subscription to inactive; set `inactive_since` once."""
    sub, db_now = await _lock_sub_with_db_now(
        db,
        subscription_id=subscription_id,
        organization_id=organization_id,
        environment=environment,
    )
    if _is_stale_event(sub, effective_at):
        res = _snapshot("ignored_stale", sub, db_now)
        await db.rollback()
        return res
    if sub.status in _INACTIVE_STATUSES:
        # Duplicate expiry MUST NOT alter existing inactive_since
        if sub.inactive_since is None:
            sub.inactive_since = db_now
            res = _snapshot("transitioned", sub, db_now)
            await db.commit()
            return res
        res = _snapshot("no_op_idempotent", sub, db_now)
        await db.commit()
        return res

    if sub.status == SubscriptionStatus.past_due:
        if is_within_past_due_grace(sub.past_due_since, db_now):
            res = _snapshot("not_yet_expired", sub, db_now)
            await db.rollback()
            return res
    elif sub.status == SubscriptionStatus.active:
        if sub.current_period_end is not None and db_now < _ensure_utc(sub.current_period_end):
            res = _snapshot("not_yet_expired", sub, db_now)
            await db.rollback()
            return res

    target_status = (
        SubscriptionStatus.unpaid
        if sub.status == SubscriptionStatus.past_due
        else SubscriptionStatus.canceled
    )
    sub.status = target_status
    if target_status == SubscriptionStatus.canceled:
        sub.canceled_at = sub.canceled_at or db_now
    sub.inactive_since = sub.inactive_since or db_now
    sub.last_webhook_event_at = _ensure_utc(effective_at)
    res = _snapshot("transitioned", sub, db_now)
    await db.commit()
    return res


async def apply_subscription_reactivated(
    db: AsyncSession,
    *,
    subscription_id: uuid.UUID,
    organization_id: uuid.UUID,
    environment: str,
    effective_at: datetime,
) -> SubscriptionTransitionResult:
    """Restore active subscription status without creating duplicate periods or credit grants."""
    sub, db_now = await _lock_sub_with_db_now(
        db,
        subscription_id=subscription_id,
        organization_id=organization_id,
        environment=environment,
    )
    if _is_stale_event(sub, effective_at):
        res = _snapshot("ignored_stale", sub, db_now)
        await db.rollback()
        return res
    if (
        sub.status == SubscriptionStatus.active
        and sub.cancel_at_period_end is False
        and sub.past_due_since is None
        and sub.inactive_since is None
    ):
        res = _snapshot("no_op_idempotent", sub, db_now)
        await db.commit()
        return res

    if sub.status in _INACTIVE_STATUSES:
        period = (
            await db.execute(
                select(OrganizationBillingPeriod).where(
                    OrganizationBillingPeriod.organization_id == organization_id,
                    OrganizationBillingPeriod.is_active == True,
                )
            )
        ).scalar_one_or_none()
        if (
            period is None
            or period.is_blocked
            or period.period_end is None
            or db_now >= _ensure_utc(period.period_end)
            or (period.subscription_id is not None and period.subscription_id != sub.id)
        ):
            await db.rollback()
            raise SubscriptionTransitionError(
                "Reactivation from inactive status requires an active, non-expired billing period."
            )

    sub.status = SubscriptionStatus.active
    sub.cancel_at_period_end = False
    sub.past_due_since = None
    sub.inactive_since = None
    sub.last_webhook_event_at = _ensure_utc(effective_at)
    res = _snapshot("transitioned", sub, db_now)
    await db.commit()
    return res
