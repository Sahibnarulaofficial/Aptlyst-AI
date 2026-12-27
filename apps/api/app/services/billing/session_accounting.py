"""Isolated visitor session-accounting service (Stage F.4.4).

Uses the existing Stage F.3 database schema (`SessionAllowance`,
`PrepaidSessionPack`, `ConversationSession`) without touching Aptlyst Credits,
public chat routes, or the generation orchestrator.

Commercial rules enforced:
- Widget opening NEVER creates or consumes a session (caller invokes this only
  when a visitor submits a real message).
- Active sessions expire after exactly 30 minutes of visitor inactivity.
- Visitor activity monotonically refreshes `last_visitor_activity_at` and sets
  `expires_at = last_visitor_activity_at + 30 minutes`.
- Active conversations continue to completion even when remaining monthly
  allowances and prepaid packs are exhausted.
- New sessions require an eligible persisted active subscription and billing
  period (environment-matched).
- Consumption order: `included_monthly` first, then `prepaid_pack` FIFO by
  `(purchased_at ASC, id ASC)`.
- Prepaid session packs never expire on subscription inactivity; they are simply
  unusable until the subscription is eligible again.
- Strictly independent of Aptlyst Credits / Gemini Helium.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings, validate_deployment_environment
from app.models.billing import OrganizationBillingPeriod
from app.models.conversation import Conversation, ConversationStatus
from app.models.runtime_config_and_sessions import (
    ConversationSession,
    PrepaidSessionPack,
    SessionAllowance,
)
from app.models.subscription import Subscription, SubscriptionStatus

SESSION_INACTIVITY_WINDOW: timedelta = timedelta(minutes=30)


class SessionAccountingError(Exception):
    """Base sanitized error for session accounting operations."""


class SessionTenantError(SessionAccountingError):
    """Raised on missing or mismatched organization/chatbot/conversation ownership."""


class SessionSubscriptionIneligibleError(SessionAccountingError):
    """Raised when persisted subscription or billing-period eligibility fails."""


class SessionAllowanceExhaustedError(SessionAccountingError):
    """Raised when both monthly allowance and prepaid session packs are exhausted."""


class SessionIdempotencyConflictError(SessionAccountingError):
    """Raised when an idempotency key is reused with conflicting parameters."""


class SessionConcurrencyConflictError(SessionAccountingError):
    """Raised when a concurrent transaction raced to create the same active session."""


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _normalize_idempotency_key(raw: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise SessionAccountingError("idempotency_key must be a non-empty string.")
    key = raw.strip()
    if len(key) > 128:
        raise SessionAccountingError("idempotency_key exceeds maximum length of 128 characters.")
    return key


@dataclass(frozen=True)
class SessionAccountingResult:
    """Typed outcome of processing a visitor message against session accounting."""

    action: Literal["created", "refreshed", "replayed"]
    session: ConversationSession
    allowance_source: Literal["included_monthly", "prepaid_pack"]
    session_consumed: bool
    replayed: bool = False


async def _verify_active_subscription_and_period(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    current_time: datetime,
) -> OrganizationBillingPeriod:
    """Verify persisted billing period and environment-matched subscription eligibility."""
    period = (
        await db.execute(
            select(OrganizationBillingPeriod).where(
                OrganizationBillingPeriod.organization_id == organization_id,
                OrganizationBillingPeriod.is_active == True,
            )
        )
    ).scalar_one_or_none()

    if period is None or not period.is_active or period.organization_id != organization_id:
        raise SessionSubscriptionIneligibleError(
            "No active billing period found for organization."
        )
    if period.is_blocked:
        raise SessionSubscriptionIneligibleError(
            "Organization billing period is blocked."
        )
    if period.period_end is None or current_time >= _ensure_utc(period.period_end):
        raise SessionSubscriptionIneligibleError(
            "Organization billing period has expired."
        )

    try:
        _, is_prod = validate_deployment_environment(getattr(settings, "environment", None))
    except ValueError:
        raise SessionSubscriptionIneligibleError(
            "Deployment environment provenance is invalid; failing closed."
        ) from None

    required_sub_env = "live" if is_prod else "test"
    all_subs = [
        s
        for s in (
            await db.execute(
                select(Subscription)
                .where(
                    Subscription.organization_id == organization_id,
                    Subscription.environment == required_sub_env,
                )
                .order_by(Subscription.created_at.desc())
            )
        )
        .scalars()
        .all()
        if isinstance(getattr(s, "environment", None), str)
        and s.environment.strip().lower() == required_sub_env
    ]

    eligible = [
        s
        for s in all_subs
        if s.status in (SubscriptionStatus.active, SubscriptionStatus.past_due)
    ]
    if len(eligible) != 1:
        raise SessionSubscriptionIneligibleError(
            "Active eligible subscription is required to start a new session."
        )

    sub = eligible[0]
    from app.models.commercial_lifecycle import BillingDispute

    if any(getattr(s, "dispute_frozen", False) is True for s in all_subs):
        raise SessionSubscriptionIneligibleError(
            "New visitor conversations are paused while a payment dispute is unresolved."
        )
    try:
        open_dispute = (
            await db.execute(
                select(BillingDispute.id)
                .where(
                    BillingDispute.organization_id == organization_id,
                    BillingDispute.environment == required_sub_env,
                    BillingDispute.status == "open",
                )
                .limit(1)
            )
        ).scalar_one_or_none()
    except Exception as exc:
        raise SessionSubscriptionIneligibleError(
            "Unable to verify payment dispute status; failing closed."
        ) from exc
    if open_dispute is not None:
        raise SessionSubscriptionIneligibleError(
            "New visitor conversations are paused while a payment dispute is unresolved."
        )
    if sub.status == SubscriptionStatus.active:
        if sub.current_period_end is None or current_time >= _ensure_utc(sub.current_period_end):
            raise SessionSubscriptionIneligibleError(
                "Subscription period has expired."
            )
    elif sub.status == SubscriptionStatus.past_due:
        if sub.past_due_since is None:
            raise SessionSubscriptionIneligibleError(
                "Past-due subscription is missing grace anchor."
            )
        grace_deadline = _ensure_utc(sub.past_due_since) + timedelta(
            days=settings.billing_grace_period_days
        )
        if current_time >= grace_deadline:
            raise SessionSubscriptionIneligibleError(
                "Subscription past-due grace period has expired."
            )

    return period


async def record_visitor_message_session(
    db: AsyncSession,
    *,
    conversation_id: uuid.UUID,
    chatbot_id: uuid.UUID,
    expected_tenant_org_id: uuid.UUID,
    idempotency_key: str,
    now: datetime | None = None,
) -> SessionAccountingResult:
    """Start or refresh a billable visitor session for a real incoming visitor message.

    Caller owns the outer transaction commit/rollback boundary. All row locks are
    short-lived and must NEVER be held across LLM inference or external I/O.
    """
    if not isinstance(conversation_id, uuid.UUID):
        raise SessionTenantError("Valid conversation_id is required.")
    if not isinstance(chatbot_id, uuid.UUID):
        raise SessionTenantError("Valid chatbot_id is required.")
    if not isinstance(expected_tenant_org_id, uuid.UUID):
        raise SessionTenantError("Valid expected_tenant_org_id is required.")

    clean_idem_key = _normalize_idempotency_key(idempotency_key)
    if not isinstance(conversation_id, uuid.UUID):
        raise SessionTenantError("Valid conversation_id is required.")
    if not isinstance(expected_tenant_org_id, uuid.UUID):
        raise SessionTenantError("Valid expected_tenant_org_id is required.")
    current_time = _ensure_utc(now or datetime.now(timezone.utc))

    # 1. Verify and lock conversation strictly scoped to (id, chatbot_id, org_id).
    conv = (
        await db.execute(
            select(Conversation)
            .where(
                Conversation.id == conversation_id,
                Conversation.chatbot_id == chatbot_id,
                Conversation.organization_id == expected_tenant_org_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if (
        conv is None
        or conv.organization_id != expected_tenant_org_id
        or conv.chatbot_id != chatbot_id
    ):
        raise SessionTenantError(
            "Conversation not found for the authorized chatbot and organization."
        )
    if conv.status is not None and conv.status != ConversationStatus.active:
        raise SessionAccountingError(
            "Cannot start or refresh a billable session on an inactive conversation."
        )

    # 2. Idempotency replay check (exact key scoped to organization).
    existing_by_key = (
        await db.execute(
            select(ConversationSession).where(
                ConversationSession.organization_id == expected_tenant_org_id,
                ConversationSession.idempotency_key == clean_idem_key,
            )
        )
    ).scalar_one_or_none()
    if existing_by_key is not None:
        if (
            existing_by_key.conversation_id != conversation_id
            or existing_by_key.chatbot_id != chatbot_id
        ):
            raise SessionIdempotencyConflictError(
                "Session idempotency_key conflict across conversation or chatbot."
            )
        return SessionAccountingResult(
            action="replayed",
            session=existing_by_key,
            allowance_source=existing_by_key.allowance_source,  # type: ignore[arg-type]
            session_consumed=False,
            replayed=True,
        )

    # 3. Check for existing active session (lock row to prevent activity/expiry race).
    active_session = (
        await db.execute(
            select(ConversationSession)
            .where(
                ConversationSession.conversation_id == conversation_id,
                ConversationSession.organization_id == expected_tenant_org_id,
                ConversationSession.status == "active",
            )
            .with_for_update()
        )
    ).scalar_one_or_none()

    if active_session is not None:
        expires_utc = _ensure_utc(active_session.expires_at)
        if expires_utc > current_time:
            # Active conversation continues even if monthly/pack balances are now exhausted.
            last_activity = _ensure_utc(active_session.last_visitor_activity_at)
            new_activity = max(last_activity, current_time)
            active_session.last_visitor_activity_at = new_activity
            active_session.expires_at = new_activity + SESSION_INACTIVITY_WINDOW
            await db.flush()
            return SessionAccountingResult(
                action="refreshed",
                session=active_session,
                allowance_source=active_session.allowance_source,  # type: ignore[arg-type]
                session_consumed=False,
            )
        # Stale active session -> preserve as expired historical record before starting a new one.
        active_session.status = "expired"
        await db.flush()

    # 4. New session requires eligible active subscription & billing period.
    period = await _verify_active_subscription_and_period(
        db,
        organization_id=expected_tenant_org_id,
        current_time=current_time,
    )

    # 5. Atomic consumption: included monthly allowance first, then FIFO prepaid packs.
    allowance_source: Literal["included_monthly", "prepaid_pack"]
    session_allowance_id: uuid.UUID | None = None
    prepaid_pack_id: uuid.UUID | None = None

    allowance = (
        await db.execute(
            select(SessionAllowance)
            .where(
                SessionAllowance.organization_id == expected_tenant_org_id,
                SessionAllowance.billing_period_id == period.id,
                SessionAllowance.status == "active",
            )
            .with_for_update()
        )
    ).scalar_one_or_none()

    if allowance is not None and allowance.consumed_sessions < allowance.granted_sessions:
        allowance.consumed_sessions += 1
        allowance_source = "included_monthly"
        session_allowance_id = allowance.id
    else:
        packs = (
            await db.execute(
                select(PrepaidSessionPack)
                .where(
                    PrepaidSessionPack.organization_id == expected_tenant_org_id,
                    PrepaidSessionPack.status == "active",
                )
                .order_by(PrepaidSessionPack.purchased_at.asc(), PrepaidSessionPack.id.asc())
                .with_for_update()
            )
        ).scalars().all()

        selected_pack = next(
            (p for p in packs if p.consumed_sessions < p.granted_sessions),
            None,
        )
        if selected_pack is None:
            raise SessionAllowanceExhaustedError(
                "No remaining monthly session allowance or prepaid session pack balance."
            )
        selected_pack.consumed_sessions += 1
        if selected_pack.consumed_sessions >= selected_pack.granted_sessions:
            selected_pack.status = "exhausted"
        allowance_source = "prepaid_pack"
        prepaid_pack_id = selected_pack.id

    new_session = ConversationSession(
        id=uuid.uuid4(),
        organization_id=expected_tenant_org_id,
        chatbot_id=chatbot_id,
        conversation_id=conversation_id,
        billing_period_id=period.id,
        status="active",
        allowance_source=allowance_source,
        session_allowance_id=session_allowance_id,
        prepaid_pack_id=prepaid_pack_id,
        started_at=current_time,
        last_visitor_activity_at=current_time,
        expires_at=current_time + SESSION_INACTIVITY_WINDOW,
        idempotency_key=clean_idem_key,
    )
    db.add(new_session)
    try:
        await db.flush()
    except IntegrityError as exc:
        raise SessionConcurrencyConflictError(
            "Concurrent session creation conflict; transaction must roll back."
        ) from exc

    return SessionAccountingResult(
        action="created",
        session=new_session,
        allowance_source=allowance_source,
        session_consumed=True,
    )


async def expire_stale_session(
    db: AsyncSession,
    *,
    conversation_id: uuid.UUID,
    expected_tenant_org_id: uuid.UUID,
    now: datetime | None = None,
) -> ConversationSession | None:
    """Expire an active session only if `expires_at <= now` under row lock.

    Protects against racing with a simultaneous incoming visitor message that
    refreshed `expires_at` forward.
    """
    if not isinstance(conversation_id, uuid.UUID):
        raise SessionTenantError("Valid conversation_id is required.")
    if not isinstance(expected_tenant_org_id, uuid.UUID):
        raise SessionTenantError("Valid expected_tenant_org_id is required.")
    current_time = _ensure_utc(now or datetime.now(timezone.utc))
    active = (
        await db.execute(
            select(ConversationSession)
            .where(
                ConversationSession.conversation_id == conversation_id,
                ConversationSession.organization_id == expected_tenant_org_id,
                ConversationSession.status == "active",
            )
            .with_for_update()
        )
    ).scalar_one_or_none()

    if active is None:
        return None
    if _ensure_utc(active.expires_at) > current_time:
        return None

    active.status = "expired"
    await db.flush()
    return active


@dataclass(frozen=True)
class SessionReleaseResult:
    """Outcome of a failed-generation session release evaluation (Stage F.6.3)."""

    action: Literal["released", "replayed", "kept_consumed"]
    session: ConversationSession
    session_released: bool
    reason: str


async def release_session_on_pre_dispatch_failure(
    db: AsyncSession,
    *,
    session_id: uuid.UUID,
    expected_tenant_org_id: uuid.UUID,
    release_idempotency_key: str,
    processing_started: bool,
    definite_pre_dispatch_rejection: bool,
    partial_output_delivered: bool = False,
    provider_mode: str = "managed_gemini",
    reason: str = "definite_pre_dispatch_rejection",
    now: datetime | None = None,
) -> SessionReleaseResult:
    """Release a consumed session ONLY when provider processing definitively never started.

    Approved Stage F.6.3 policy:
    - Definite pre-processing / pre-dispatch rejection -> release session & restore allowance.
    - Processing started, partial output delivered, or uncertain outcome -> keep consumed.
    - Applies identically across managed Gemini, BYOK, and Groq.
    - Strictly independent of Aptlyst Credit accounting.
    """
    if not isinstance(session_id, uuid.UUID):
        raise SessionTenantError("Valid session_id is required.")
    if not isinstance(expected_tenant_org_id, uuid.UUID):
        raise SessionTenantError("Valid expected_tenant_org_id is required.")
    clean_idem = _normalize_idempotency_key(release_idempotency_key)
    current_time = _ensure_utc(now or datetime.now(timezone.utc))

    # Idempotency check across org
    existing = (
        await db.execute(
            select(ConversationSession).where(
                ConversationSession.organization_id == expected_tenant_org_id,
                ConversationSession.release_idempotency_key == clean_idem,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        if existing.id != session_id:
            raise SessionIdempotencyConflictError(
                "release_idempotency_key conflict across different sessions."
            )
        return SessionReleaseResult(
            action="replayed",
            session=existing,
            session_released=False,
            reason=existing.release_reason or "already_released",
        )

    conv_session = (
        await db.execute(
            select(ConversationSession)
            .where(
                ConversationSession.id == session_id,
                ConversationSession.organization_id == expected_tenant_org_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if conv_session is None or conv_session.organization_id != expected_tenant_org_id:
        raise SessionTenantError("Conversation session not found for organization.")

    if conv_session.status == "released":
        return SessionReleaseResult(
            action="replayed",
            session=conv_session,
            session_released=False,
            reason=conv_session.release_reason or "already_released",
        )

    # Strictly keep consumed unless ALL pre-dispatch conditions are definitively proven.
    if processing_started or partial_output_delivered or not definite_pre_dispatch_rejection:
        keep_reason = (
            "partial_output_delivered"
            if partial_output_delivered
            else "processing_started"
            if processing_started
            else "uncertain_outcome_kept_for_reconciliation"
        )
        return SessionReleaseResult(
            action="kept_consumed",
            session=conv_session,
            session_released=False,
            reason=f"{provider_mode}:{keep_reason}",
        )

    # Decrement the exact source counter atomically under row lock.
    if conv_session.allowance_source == "included_monthly":
        allowance = (
            await db.execute(
                select(SessionAllowance)
                .where(
                    SessionAllowance.id == conv_session.session_allowance_id,
                    SessionAllowance.organization_id == expected_tenant_org_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if allowance is not None and allowance.consumed_sessions > 0:
            allowance.consumed_sessions -= 1
    elif conv_session.allowance_source == "prepaid_pack":
        pack = (
            await db.execute(
                select(PrepaidSessionPack)
                .where(
                    PrepaidSessionPack.id == conv_session.prepaid_pack_id,
                    PrepaidSessionPack.organization_id == expected_tenant_org_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if pack is not None and pack.consumed_sessions > 0:
            pack.consumed_sessions -= 1
            if pack.status == "exhausted" and pack.consumed_sessions < pack.granted_sessions:
                pack.status = "active"

    clean_reason = (reason or "definite_pre_dispatch_rejection").strip()[:128]
    conv_session.status = "released"
    conv_session.released_at = current_time
    conv_session.release_reason = f"{provider_mode}:{clean_reason}"[:128]
    conv_session.release_idempotency_key = clean_idem
    await db.flush()

    return SessionReleaseResult(
        action="released",
        session=conv_session,
        session_released=True,
        reason=conv_session.release_reason,
    )
