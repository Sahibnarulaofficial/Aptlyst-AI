"""Prepaid conversation session-pack purchase & lifecycle service (Stage F.5.5.4C).

Strictly separate from the Aptlyst Credit ledger and purchased AI credit
lifecycle (`purchased_credits.py`).

Rules enforced:
- Every prepaid session-pack purchase requires a validated positive integer
  `granted_sessions`, non-empty `purchase_reference`, non-empty `idempotency_key`,
  verified tenant context, matching subscription environment, and active (or
  within-72h past-due grace) subscription.
- Grants execute atomically via `billing_ledger.grant_prepaid_session_pack(...)`
  using an HMAC-authenticated `aptlyst-billing-admin` token (`op='session_pack_grant'`,
  `pool='prepaid_session_pack'`).
- Replays return the existing append-only provenance event without double-granting.
- Conflicting reuse of an `idempotency_key` or `purchase_reference` fails closed.
- Prepaid session packs NEVER expire on subscription inactivity: balances are
  preserved while inactive, blocked from consumption by `session_accounting.py`,
  and immediately usable again upon valid subscription reactivation.
- Included monthly `SessionAllowance` is always consumed before prepaid packs;
  prepaid packs are consumed FIFO by `(purchased_at ASC, id ASC)`.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import time
import uuid

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.billing import OrganizationBillingPeriod
from app.models.runtime_config_and_sessions import PrepaidSessionPack, SessionAllowance
from app.models.subscription import Subscription, SubscriptionStatus
from app.services.billing.credit_ledger.contract import VerifiedTenantContext
from app.services.billing.lifecycle_service import (
    BillingLifecycleTenantError,
    BillingLifecycleValidationError,
)
from app.services.billing.subscription_transitions import is_within_past_due_grace

ADMIN_AUDIENCE: str = "aptlyst-billing-admin"
SESSION_PACK_GRANT_OP: str = "session_pack_grant"
PREPAID_SESSION_PACK_POOL_CLAIM: str = "prepaid_session_pack"


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_str(val: str) -> str:
    return _b64u(val.encode("utf-8"))


def _sha256_hex(val: str) -> str:
    return hashlib.sha256(val.encode("utf-8")).hexdigest()


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def sign_session_pack_grant_token(
    *,
    key_id: str,
    secret_bytes: bytes,
    organization_id: uuid.UUID,
    subscription_id: uuid.UUID,
    billing_period_id: uuid.UUID,
    granted_sessions: int,
    idempotency_key: str,
    purchase_reference: str,
    actor_user_id: uuid.UUID,
    ttl_seconds: int = 30,
    now_epoch: int | None = None,
) -> str:
    """Build canonical 14-part HMAC-SHA256 `aptlyst-billing-admin` token for session-pack grants."""
    if not key_id or not key_id.strip():
        raise BillingLifecycleValidationError("key_id must be non-empty.")
    if not secret_bytes:
        raise BillingLifecycleValidationError("secret_bytes must be non-empty.")
    if isinstance(granted_sessions, bool) or not isinstance(granted_sessions, int) or granted_sessions <= 0:
        raise BillingLifecycleValidationError("granted_sessions must be a positive integer.")
    if not (1 <= ttl_seconds <= 60):
        raise BillingLifecycleValidationError("ttl_seconds must be within 1..60.")

    clean_idem = idempotency_key.strip() if isinstance(idempotency_key, str) else ""
    clean_ref = purchase_reference.strip() if isinstance(purchase_reference, str) else ""
    if not clean_idem or len(clean_idem) > 128:
        raise BillingLifecycleValidationError("idempotency_key must be 1..128 non-whitespace chars.")
    if not clean_ref or len(clean_ref) > 128:
        raise BillingLifecycleValidationError("purchase_reference must be 1..128 non-whitespace chars.")

    exp = (int(time.time()) if now_epoch is None else int(now_epoch)) + ttl_seconds
    parts = [
        "v1",
        key_id.strip(),
        ADMIN_AUDIENCE,
        SESSION_PACK_GRANT_OP,
        str(organization_id),
        str(subscription_id),
        str(billing_period_id),
        _b64u_str(PREPAID_SESSION_PACK_POOL_CLAIM),
        str(granted_sessions),
        _b64u_str(clean_idem),
        str(exp),
        "-",
        _sha256_hex(clean_ref),
        str(actor_user_id),
    ]
    payload_bytes = "|".join(parts).encode("utf-8")
    payload_b64 = _b64u(payload_bytes)
    mac_b64 = _b64u(hmac.new(secret_bytes, payload_bytes, hashlib.sha256).digest())
    return f"v1.{key_id.strip()}.{payload_b64}.{mac_b64}"


@dataclass(frozen=True)
class PrepaidSessionPackEventDTO:
    id: uuid.UUID
    organization_id: uuid.UUID
    pack_id: uuid.UUID
    subscription_id: uuid.UUID
    billing_period_id: uuid.UUID
    event_type: str
    granted_sessions: int
    purchase_reference: str
    idempotency_key: str
    actor_user_id: uuid.UUID
    auth_key_id: str
    actor_role: str
    created_at: datetime


@dataclass(frozen=True)
class OrganizationSessionBalance:
    organization_id: uuid.UUID
    included_remaining: int
    prepaid_remaining: int
    active_pack_count: int
    usable_now: bool


async def grant_prepaid_session_pack_purchase(
    db: AsyncSession,
    *,
    billing_db: AsyncSession,
    tenant: VerifiedTenantContext,
    subscription_id: uuid.UUID,
    billing_period_id: uuid.UUID,
    environment: str,
    granted_sessions: int,
    purchase_reference: str,
    idempotency_key: str,
    actor_user_id: uuid.UUID,
    auth_token: str,
) -> PrepaidSessionPackEventDTO:
    """Validate purchase preconditions and invoke the atomic HMAC-verified grant RPC.

    Releases the local read transaction before invoking `billing_db` so locks are
    never held across separate database connections.
    """
    if isinstance(granted_sessions, bool) or not isinstance(granted_sessions, int) or granted_sessions <= 0:
        raise BillingLifecycleValidationError("granted_sessions must be a positive integer.")

    clean_ref = purchase_reference.strip() if isinstance(purchase_reference, str) else ""
    clean_idem = idempotency_key.strip() if isinstance(idempotency_key, str) else ""
    if not clean_ref or len(clean_ref) > 128:
        raise BillingLifecycleValidationError("purchase_reference must be 1..128 characters.")
    if not clean_idem or len(clean_idem) > 128:
        raise BillingLifecycleValidationError("idempotency_key must be 1..128 characters.")
    if not auth_token or not auth_token.strip():
        raise BillingLifecycleValidationError("auth_token is required.")

    pair = (
        await db.execute(
            select(Subscription, func.clock_timestamp()).where(
                Subscription.id == subscription_id,
                Subscription.organization_id == tenant.organization_id,
            )
        )
    ).one_or_none()
    if pair is None:
        raise BillingLifecycleTenantError("Subscription not found for verified organization.")

    sub, db_now = pair
    db_now = _ensure_utc(db_now)
    if (getattr(sub, "environment", "") or "").strip().lower() != environment.strip().lower():
        raise BillingLifecycleTenantError(
            "Event environment does not match persisted subscription environment."
        )
    if sub.status == SubscriptionStatus.past_due:
        if not is_within_past_due_grace(sub.past_due_since, db_now):
            raise BillingLifecycleValidationError(
                "Subscription past-due grace period has expired; session-pack purchase blocked."
            )
    elif sub.status != SubscriptionStatus.active:
        raise BillingLifecycleValidationError(
            "Active eligible subscription is required for prepaid session-pack purchases."
        )

    period = (
        await db.execute(
            select(OrganizationBillingPeriod).where(
                OrganizationBillingPeriod.id == billing_period_id,
                OrganizationBillingPeriod.organization_id == tenant.organization_id,
            )
        )
    ).scalar_one_or_none()
    if period is None or period.organization_id != tenant.organization_id:
        raise BillingLifecycleTenantError("Billing period not found for verified organization.")
    if period.subscription_id is not None and period.subscription_id != sub.id:
        raise BillingLifecycleValidationError(
            "Billing period does not belong to the referenced subscription."
        )

    # Release local read transaction before invoking the billing-role RPC session
    await db.rollback()

    res = await billing_db.execute(
        text(
            "SELECT * FROM billing_ledger.grant_prepaid_session_pack("
            ":org, :sub, :bp, :qty, :ref, :idem, :actor, :tok)"
        ),
        {
            "org": tenant.organization_id,
            "sub": subscription_id,
            "bp": billing_period_id,
            "qty": granted_sessions,
            "ref": clean_ref,
            "idem": clean_idem,
            "actor": actor_user_id,
            "tok": auth_token,
        },
    )
    row = res.mappings().one()
    return PrepaidSessionPackEventDTO(
        id=row["id"],
        organization_id=row["organization_id"],
        pack_id=row["pack_id"],
        subscription_id=row["subscription_id"],
        billing_period_id=row["billing_period_id"],
        event_type=row["event_type"],
        granted_sessions=row["granted_sessions"],
        purchase_reference=row["purchase_reference"],
        idempotency_key=row["idempotency_key"],
        actor_user_id=row["actor_user_id"],
        auth_key_id=row["auth_key_id"],
        actor_role=row["actor_role"],
        created_at=row["created_at"],
    )


async def get_organization_session_balance(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    environment: str,
    now: datetime | None = None,
) -> OrganizationSessionBalance:
    """Return preserved included + prepaid session balances and current usability.

    Prepaid packs are never expired on subscription inactivity; `usable_now` is
    False while the subscription is inactive and flips back to True once a
    valid subscription reactivation completes.
    """
    current_time = _ensure_utc(now or datetime.now(timezone.utc))
    clean_env = environment.strip().lower()

    subs = (
        await db.execute(
            select(Subscription).where(
                Subscription.organization_id == organization_id,
                Subscription.environment == clean_env,
            )
        )
    ).scalars().all()
    usable = False
    for s in subs:
        if getattr(s, "dispute_frozen", False) is True:
            continue
        if s.status == SubscriptionStatus.active and s.current_period_end is not None:
            if current_time < _ensure_utc(s.current_period_end):
                usable = True
                break
        elif s.status == SubscriptionStatus.past_due:
            if is_within_past_due_grace(s.past_due_since, current_time):
                usable = True
                break

    included_remaining = 0
    period = (
        await db.execute(
            select(OrganizationBillingPeriod).where(
                OrganizationBillingPeriod.organization_id == organization_id,
                OrganizationBillingPeriod.is_active == True,
                OrganizationBillingPeriod.is_blocked == False,
            )
        )
    ).scalar_one_or_none()
    if period is not None:
        allowance = (
            await db.execute(
                select(SessionAllowance).where(
                    SessionAllowance.organization_id == organization_id,
                    SessionAllowance.billing_period_id == period.id,
                    SessionAllowance.status == "active",
                )
            )
        ).scalar_one_or_none()
        if allowance is not None:
            included_remaining = max(0, allowance.granted_sessions - allowance.consumed_sessions)

    packs = (
        await db.execute(
            select(PrepaidSessionPack).where(
                PrepaidSessionPack.organization_id == organization_id,
                PrepaidSessionPack.status == "active",
            )
        )
    ).scalars().all()
    prepaid_remaining = sum(max(0, p.granted_sessions - p.consumed_sessions) for p in packs)

    return OrganizationSessionBalance(
        organization_id=organization_id,
        included_remaining=included_remaining,
        prepaid_remaining=prepaid_remaining,
        active_pack_count=len(packs),
        usable_now=usable,
    )
