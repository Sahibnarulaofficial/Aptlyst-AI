"""Free-trial lifecycle, authoritative 7-day expiry, and read-only guard (Stage F.5.5.4D).

Commercial rules enforced:
- Free signup trial lasts exactly 7 days (`FREE_TRIAL_DURATION_DAYS = 7`).
- No payment method is required to start the trial (`provider='internal_trial'`).
- Trial inference uses Groq exclusively (never Gemini); enforced in `entitlements.py`.
- Trial usage allowance quantity remains undecided (`monthly_token_quota=0`, no
  invented trial credit grant).
- Trial expiry does NOT automatically convert the org into a paid subscriber,
  does NOT grant Aptlyst Credits, and does NOT activate paid Gemini inference.
- Expired free trials use `SubscriptionStatus.paused` (with `inactive_since`)
  so they never collide with F.5.5.4B paid purchased-credit 10-day expiry sweeps.
- After trial expiry, the dashboard remains readable (`can_read=True`), while
  protected mutations are blocked server-side (`can_mutate=False`).
- A separately activated valid paid subscription always takes strict precedence
  over any active or expired free-trial record; a delayed expiry worker can
  never deactivate a paid organization.

Zero schema migrations, zero Razorpay integration, zero recurring scheduler activation.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal
import uuid

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.billing import OrganizationBillingPeriod
from app.models.organization import Organization
from app.models.subscription import Subscription, SubscriptionStatus
from app.services.billing.subscription_transitions import is_within_past_due_grace

FREE_TRIAL_DURATION_DAYS: int = 7
FREE_TRIAL_WINDOW: timedelta = timedelta(days=FREE_TRIAL_DURATION_DAYS)
TRIAL_PROVIDER_NAME: str = "internal_trial"
TRIAL_PLAN_TIER: str = "free"


class TrialLifecycleError(Exception):
    """Base sanitized error for free-trial lifecycle operations."""


class TrialLifecycleTenantError(TrialLifecycleError):
    """Raised when organization context is missing, invalid, or mismatched."""


class TrialLifecycleValidationError(TrialLifecycleError):
    """Raised when trial lifecycle inputs fail validation."""


class TrialAlreadyExistsError(TrialLifecycleError):
    """Raised when attempting to start a duplicate free trial or overwrite a paid sub."""


class TrialEntitlementRequiredError(TrialLifecycleError):
    """Raised server-side when a mutation requires an active trial or paid subscription."""


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_env(environment: str) -> str:
    clean = (environment or "").strip().lower()
    if clean not in ("test", "live"):
        raise TrialLifecycleValidationError("environment must be 'test' or 'live'.")
    return clean


@dataclass(frozen=True)
class TrialStartResult:
    organization_id: uuid.UUID
    subscription: Subscription
    billing_period: OrganizationBillingPeriod
    trial_started_at: datetime
    trial_ends_at: datetime


@dataclass(frozen=True)
class TrialExpiryResult:
    status: Literal[
        "expired",
        "already_expired",
        "not_yet_expired",
        "paid_subscription_active",
        "not_found",
    ]
    organization_id: uuid.UUID
    subscription_id: uuid.UUID | None
    trial_ends_at: datetime | None
    db_now: datetime


@dataclass(frozen=True)
class DashboardAccessDecision:
    organization_id: uuid.UUID
    can_read: bool
    can_mutate: bool
    is_read_only: bool
    is_trial: bool
    is_paid: bool
    reason: str


def _is_paid_subscription_eligible(sub: Subscription, current_time: datetime) -> bool:
    tier = (sub.plan_tier or "").strip().lower()
    if not tier or tier == TRIAL_PLAN_TIER:
        return False
    if getattr(sub, "dispute_frozen", False) is True:
        return False
    if sub.status == SubscriptionStatus.active:
        return sub.current_period_end is not None and current_time < _ensure_utc(sub.current_period_end)
    if sub.status == SubscriptionStatus.past_due:
        return is_within_past_due_grace(sub.past_due_since, current_time)
    return False


async def start_free_trial(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    environment: str,
    now: datetime | None = None,
) -> TrialStartResult:
    """Create an authoritative 7-day free signup trial without requiring payment details.

    Acquires an org-scoped transaction-level advisory lock so concurrent signup
    attempts can never create duplicate free trials.
    """
    if not isinstance(organization_id, uuid.UUID):
        raise TrialLifecycleTenantError("Valid organization_id is required.")
    clean_env = _normalize_env(environment)

    # Deadlock-free org-scoped lock serializing trial creation per organization
    await db.execute(
        text(
            "SELECT pg_catalog.pg_advisory_xact_lock("
            "pg_catalog.hashtextextended(:lock_key, 0))"
        ),
        {"lock_key": f"{organization_id}:free_trial"},
    )

    org_row = (
        await db.execute(
            select(Organization.id, func.clock_timestamp()).where(Organization.id == organization_id)
        )
    ).one_or_none()
    if org_row is None:
        raise TrialLifecycleTenantError("Organization not found.")
    _, db_now = org_row
    trial_start = _ensure_utc(now if now is not None else db_now)
    trial_end = trial_start + FREE_TRIAL_WINDOW

    existing_subs = (
        await db.execute(
            select(Subscription).where(
                Subscription.organization_id == organization_id,
                Subscription.environment == clean_env,
            )
        )
    ).scalars().all()
    for s in existing_subs:
        tier = (s.plan_tier or "").strip().lower()
        if tier == TRIAL_PLAN_TIER:
            raise TrialAlreadyExistsError("Organization has already used or started a free trial.")
        if s.status in (SubscriptionStatus.active, SubscriptionStatus.past_due):
            raise TrialAlreadyExistsError(
                "Organization already has an active paid subscription; cannot start free trial."
            )

    active_period = (
        await db.execute(
            select(OrganizationBillingPeriod).where(
                OrganizationBillingPeriod.organization_id == organization_id,
                OrganizationBillingPeriod.is_active == True,
            )
        )
    ).scalar_one_or_none()
    if active_period is not None:
        raise TrialAlreadyExistsError("Organization already has an active billing period.")

    sub = Subscription(
        id=uuid.uuid4(),
        organization_id=organization_id,
        provider=TRIAL_PROVIDER_NAME,
        provider_customer_id=f"trial_{organization_id.hex}",
        merchant_account_id=TRIAL_PROVIDER_NAME,
        environment=clean_env,
        plan_tier=TRIAL_PLAN_TIER,
        status=SubscriptionStatus.trialing,
        current_period_start=trial_start,
        current_period_end=trial_end,
        inactive_since=None,
    )
    db.add(sub)
    await db.flush()

    period = OrganizationBillingPeriod(
        id=uuid.uuid4(),
        organization_id=organization_id,
        subscription_id=sub.id,
        plan_tier=TRIAL_PLAN_TIER,
        monthly_token_quota=0,  # Trial allowance quantity intentionally undecided
        period_start=trial_start,
        period_end=trial_end,
        is_active=True,
        is_blocked=False,
    )
    db.add(period)
    await db.flush()

    return TrialStartResult(
        organization_id=organization_id,
        subscription=sub,
        billing_period=period,
        trial_started_at=trial_start,
        trial_ends_at=trial_end,
    )


async def expire_free_trial(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    environment: str,
    now: datetime | None = None,
) -> TrialExpiryResult:
    """Idempotently expire a free signup trial once its 7-day boundary has passed.

    Guarantees:
    - Paid subscription precedence: if any valid paid subscription exists, never
      modifies subscription or billing-period state.
    - Uses `FOR UPDATE` row locks so concurrent expiry workers serialize cleanly.
    - Preserves historical trial subscription and billing-period records.
    - Transitions expired trial to `paused` (never `canceled`) so F.5.5.4B's
      purchased-credit expiry sweep never targets free-trial organizations.
    """
    if not isinstance(organization_id, uuid.UUID):
        raise TrialLifecycleTenantError("Valid organization_id is required.")
    clean_env = _normalize_env(environment)

    db_now_val = (await db.execute(select(func.clock_timestamp()))).scalar_one()
    db_now = _ensure_utc(now if now is not None else db_now_val)

    subs = (
        await db.execute(
            select(Subscription)
            .where(
                Subscription.organization_id == organization_id,
                Subscription.environment == clean_env,
            )
            .order_by(Subscription.created_at.desc())
            .with_for_update()
        )
    ).scalars().all()

    # Paid subscription always takes strict precedence over any trial record
    if any(_is_paid_subscription_eligible(s, db_now) for s in subs):
        return TrialExpiryResult(
            status="paid_subscription_active",
            organization_id=organization_id,
            subscription_id=None,
            trial_ends_at=None,
            db_now=db_now,
        )

    trial_subs = [
        s for s in subs if (s.plan_tier or "").strip().lower() == TRIAL_PLAN_TIER
    ]
    if not trial_subs:
        return TrialExpiryResult(
            status="not_found",
            organization_id=organization_id,
            subscription_id=None,
            trial_ends_at=None,
            db_now=db_now,
        )

    active_trial = next(
        (s for s in trial_subs if s.status == SubscriptionStatus.trialing), None
    )
    if active_trial is None:
        latest_trial = trial_subs[0]
        return TrialExpiryResult(
            status="already_expired",
            organization_id=organization_id,
            subscription_id=latest_trial.id,
            trial_ends_at=(
                _ensure_utc(latest_trial.current_period_end)
                if latest_trial.current_period_end is not None
                else None
            ),
            db_now=db_now,
        )

    if (
        active_trial.current_period_end is not None
        and db_now < _ensure_utc(active_trial.current_period_end)
    ):
        return TrialExpiryResult(
            status="not_yet_expired",
            organization_id=organization_id,
            subscription_id=active_trial.id,
            trial_ends_at=_ensure_utc(active_trial.current_period_end),
            db_now=db_now,
        )

    active_trial.status = SubscriptionStatus.paused
    active_trial.inactive_since = db_now

    # Mark linked free billing period inactive (historical record preserved)
    periods = (
        await db.execute(
            select(OrganizationBillingPeriod)
            .where(
                OrganizationBillingPeriod.organization_id == organization_id,
                OrganizationBillingPeriod.subscription_id == active_trial.id,
                OrganizationBillingPeriod.plan_tier == TRIAL_PLAN_TIER,
                OrganizationBillingPeriod.is_active == True,
            )
            .with_for_update()
        )
    ).scalars().all()
    for p in periods:
        p.is_active = False

    await db.flush()
    return TrialExpiryResult(
        status="expired",
        organization_id=organization_id,
        subscription_id=active_trial.id,
        trial_ends_at=(
            _ensure_utc(active_trial.current_period_end)
            if active_trial.current_period_end is not None
            else None
        ),
        db_now=db_now,
    )


async def sweep_expired_free_trials(
    db: AsyncSession,
    *,
    limit: int = 100,
) -> list[TrialExpiryResult | Exception]:
    """Bounded, idempotent batch worker foundation for expired free trials.

    Does NOT activate any recurring scheduler or production worker.
    Isolates per-organization failures so one error never blocks other orgs.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 500):
        raise TrialLifecycleValidationError("limit must be an integer within 1..500.")

    rows = (
        await db.execute(
            select(Subscription.organization_id, Subscription.environment)
            .where(
                Subscription.plan_tier == TRIAL_PLAN_TIER,
                Subscription.status == SubscriptionStatus.trialing,
                Subscription.current_period_end.is_not(None),
                Subscription.current_period_end <= func.clock_timestamp(),
            )
            .order_by(Subscription.current_period_end.asc(), Subscription.id.asc())
            .limit(limit)
        )
    ).all()
    await db.rollback()

    outcomes: list[TrialExpiryResult | Exception] = []
    for org_id, env in rows:
        try:
            res = await expire_free_trial(db, organization_id=org_id, environment=env)
            await db.commit()
            outcomes.append(res)
        except Exception as exc:
            await db.rollback()
            outcomes.append(exc)
    return outcomes


async def resolve_dashboard_access(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    environment: str,
    now: datetime | None = None,
) -> DashboardAccessDecision:
    """Authoritative server-side read-only vs mutating dashboard access check.

    - Valid paid subscription -> read + mutate (takes strict precedence over trial).
    - Active free trial (strictly before 7-day expiry) -> read + mutate.
    - Expired free trial -> read-only (`can_read=True, can_mutate=False`).
    """
    if not isinstance(organization_id, uuid.UUID):
        raise TrialLifecycleTenantError("Valid organization_id is required.")
    clean_env = _normalize_env(environment)
    current_time = _ensure_utc(now or datetime.now(timezone.utc))

    subs = (
        await db.execute(
            select(Subscription)
            .where(
                Subscription.organization_id == organization_id,
                Subscription.environment == clean_env,
            )
            .order_by(Subscription.created_at.desc())
        )
    ).scalars().all()

    # 0. Payment dispute freeze restricts mutations while keeping dashboard readable
    if any(getattr(s, "dispute_frozen", False) is True for s in subs):
        return DashboardAccessDecision(
            organization_id=organization_id,
            can_read=True,
            can_mutate=False,
            is_read_only=True,
            is_trial=False,
            is_paid=True,
            reason="payment_dispute_open",
        )

    # 1. Paid subscription precedence
    if any(_is_paid_subscription_eligible(s, current_time) for s in subs):
        return DashboardAccessDecision(
            organization_id=organization_id,
            can_read=True,
            can_mutate=True,
            is_read_only=False,
            is_trial=False,
            is_paid=True,
            reason="paid_subscription_active",
        )

    # 2. Free trial check
    trial_subs = [
        s for s in subs if (s.plan_tier or "").strip().lower() == TRIAL_PLAN_TIER
    ]
    if trial_subs:
        active_trial = next(
            (s for s in trial_subs if s.status == SubscriptionStatus.trialing), None
        )
        if (
            active_trial is not None
            and active_trial.current_period_end is not None
            and current_time < _ensure_utc(active_trial.current_period_end)
        ):
            return DashboardAccessDecision(
                organization_id=organization_id,
                can_read=True,
                can_mutate=True,
                is_read_only=False,
                is_trial=True,
                is_paid=False,
                reason="trial_active",
            )
        return DashboardAccessDecision(
            organization_id=organization_id,
            can_read=True,
            can_mutate=False,
            is_read_only=True,
            is_trial=True,
            is_paid=False,
            reason="trial_expired_read_only",
        )

    return DashboardAccessDecision(
        organization_id=organization_id,
        can_read=True,
        can_mutate=False,
        is_read_only=True,
        is_trial=False,
        is_paid=False,
        reason="no_active_entitlement",
    )


async def require_dashboard_mutation_entitlement(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    environment: str,
    now: datetime | None = None,
) -> DashboardAccessDecision:
    """Server-side guard blocking protected mutations when trial is expired."""
    decision = await resolve_dashboard_access(
        db,
        organization_id=organization_id,
        environment=environment,
        now=now,
    )
    if not decision.can_mutate:
        raise TrialEntitlementRequiredError(
            "Dashboard is in read-only mode because the trial or subscription is inactive."
        )
    return decision


async def enforce_dashboard_mutation_access(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
) -> DashboardAccessDecision:
    """FastAPI-friendly wrapper enforcing read-only mode for expired trials."""
    from fastapi import HTTPException, status
    from app.config import settings, validate_deployment_environment

    _, is_prod = validate_deployment_environment(getattr(settings, "environment", None))
    env = "live" if is_prod else "test"
    try:
        return await require_dashboard_mutation_entitlement(
            db,
            organization_id=organization_id,
            environment=env,
        )
    except TrialEntitlementRequiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from exc
