"""Durable billing-event registration, claiming, fencing & recovery service (Stage F.5.5.3).

Uses the existing Stage F.5.4 / F.5.5.2 schema (`internal_billing_events`,
`internal_billing_event_conflicts`) and delegates all financial/entitlement
execution to Stage F.5.2 `process_internal_billing_event`.

No database migrations, RPC changes, Razorpay handlers, or feature-flag
activations are introduced here.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import enum
import hashlib
import json
import random
from typing import Callable, Literal
import uuid

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.internal_billing_event import (
    InternalBillingEventConflictRecord,
    InternalBillingEventRecord,
)
from app.services.billing.credit_ledger.client import (
    CreditLedgerAuthError,
    CreditLedgerIdempotencyConflictError,
    CreditLedgerPermissionError,
    CreditLedgerRPCClient,
)
from app.services.billing.credit_ledger.contract import VerifiedTenantContext
from app.services.billing.lifecycle_service import (
    BillingLifecycleTenantError,
    BillingLifecycleValidationError,
    InternalBillingEvent,
    InternalBillingEventType,
    process_internal_billing_event,
)

SUPPORTED_QUEUE_EVENT_TYPES: frozenset[InternalBillingEventType] = frozenset(
    {
        InternalBillingEventType.SUBSCRIPTION_ACTIVATED,
        InternalBillingEventType.SUBSCRIPTION_RENEWED,
        InternalBillingEventType.SUBSCRIPTION_PAYMENT_FAILED,
        InternalBillingEventType.SUBSCRIPTION_CANCELED,
        InternalBillingEventType.SUBSCRIPTION_EXPIRED,
        InternalBillingEventType.SUBSCRIPTION_REACTIVATED,
        InternalBillingEventType.TOP_UP_PURCHASED,
        InternalBillingEventType.SESSION_PACK_PURCHASED,
    }
)

DEFAULT_MAX_ATTEMPTS: int = 5
DEFAULT_BASE_RETRY_SECONDS: float = 30.0
DEFAULT_MAX_RETRY_SECONDS: float = 3600.0
DEFAULT_LEASE_DURATION_SECONDS: int = 120
MIN_LEASE_DURATION_SECONDS: int = 10
MAX_LEASE_DURATION_SECONDS: int = 900

_PERMANENT_ERROR_TYPES = (
    BillingLifecycleTenantError,
    BillingLifecycleValidationError,
    CreditLedgerIdempotencyConflictError,
    CreditLedgerAuthError,
    CreditLedgerPermissionError,
)


def _ensure_utc(dt: datetime | None) -> datetime:
    now = dt or datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _sanitize_error_code(exc: BaseException | str | None) -> str | None:
    if exc is None:
        return None
    if isinstance(exc, str):
        clean = exc.strip().replace("\n", " ").replace("\r", " ")
        return clean[:128] or "unknown_error"
    return f"{type(exc).__name__}"[:128]


def compute_event_payload_sha256(event: InternalBillingEvent) -> str:
    """Compute canonical lowercase SHA-256 hex digest over business-relevant event fields.

    Excludes transient delivery metadata (`event_id`, retry counters, lease metadata).
    """
    canonical_obj = {
        "event_type": event.event_type.value,
        "organization_id": str(event.organization_id).lower(),
        "subscription_id": str(event.subscription_id).lower(),
        "billing_period_id": str(event.billing_period_id).lower(),
        "previous_billing_period_id": (
            str(event.previous_billing_period_id).lower()
            if event.previous_billing_period_id is not None
            else None
        ),
        "plan_tier": event.plan_tier,
        "environment": event.environment,
        "effective_at": event.effective_at.astimezone(timezone.utc).isoformat(),
        "idempotency_key": event.idempotency_key,
        "source_reference": event.source_reference,
        "actor_user_id": str(event.actor_user_id).lower(),
        "approved_monthly_sessions": event.approved_monthly_sessions,
        "top_up_micro_credits": event.top_up_micro_credits,
        "session_pack_quantity": event.session_pack_quantity,
        "session_pack_purchase_reference": event.session_pack_purchase_reference,
        "audit_metadata": event.audit_metadata,
    }
    raw = json.dumps(
        canonical_obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compute_retry_delay_seconds(
    attempts: int,
    *,
    base_seconds: float = DEFAULT_BASE_RETRY_SECONDS,
    max_seconds: float = DEFAULT_MAX_RETRY_SECONDS,
    rng_uniform: Callable[[float, float], float] = random.uniform,
) -> float:
    """Compute bounded exponential backoff with equal jitter in [0.5 * cap, cap]."""
    safe_attempts = max(1, attempts)
    cap = min(max_seconds, base_seconds * (2 ** (safe_attempts - 1)))
    return rng_uniform(cap * 0.5, cap)


class EventRegistrationOutcome(str, enum.Enum):
    REGISTERED = "registered"
    REPLAY_APPLIED = "replay_applied"
    IN_PROGRESS = "in_progress"
    ALREADY_PENDING = "already_pending"
    CONFLICT = "conflict"
    DEAD_LETTER = "dead_letter"


@dataclass(frozen=True)
class EventRegistrationResult:
    outcome: EventRegistrationOutcome
    event_id: uuid.UUID
    payload_sha256: str
    status: str
    conflict_recorded: bool = False


@dataclass(frozen=True)
class ClaimedBillingEvent:
    event_id: uuid.UUID
    organization_id: uuid.UUID
    subscription_id: uuid.UUID | None
    environment: str
    source: str
    idempotency_key: str
    event_type: str
    payload_sha256: str
    lease_token: uuid.UUID
    lease_expires_at: datetime
    attempts: int


@dataclass(frozen=True)
class FinalizationResult:
    applied: bool
    status: str
    event_id: uuid.UUID
    next_retry_at: datetime | None = None
    reason: str | None = None


async def register_internal_billing_event(
    db: AsyncSession,
    *,
    event: InternalBillingEvent,
    source: str,
    now: datetime | None = None,
    commit: bool = True,
) -> EventRegistrationResult:
    """Durably register a supported `InternalBillingEvent` or detect replay/conflict."""
    clean_source = (source or "").strip()
    if not clean_source or len(clean_source) > 64:
        raise BillingLifecycleValidationError("source must be a non-empty string (<= 64 chars).")
    if event.event_type not in SUPPORTED_QUEUE_EVENT_TYPES:
        raise BillingLifecycleValidationError(
            f"Unsupported event_type '{event.event_type.value}' for durable billing queue."
        )

    current_time = _ensure_utc(now)
    payload_hash = compute_event_payload_sha256(event)

    insert_stmt = (
        pg_insert(InternalBillingEventRecord)
        .values(
            id=event.event_id,
            organization_id=event.organization_id,
            subscription_id=event.subscription_id,
            environment=event.environment,
            source=clean_source,
            idempotency_key=event.idempotency_key,
            event_type=event.event_type.value,
            payload_sha256=payload_hash,
            status="received",
            attempts=0,
            effective_at=event.effective_at.astimezone(timezone.utc),
        )
        .on_conflict_do_nothing(
            index_elements=["organization_id", "environment", "source", "idempotency_key"]
        )
        .returning(InternalBillingEventRecord.id)
    )
    inserted_id = (await db.execute(insert_stmt)).scalar_one_or_none()
    if inserted_id is not None:
        if commit:
            await db.commit()
        else:
            await db.flush()
        return EventRegistrationResult(
            outcome=EventRegistrationOutcome.REGISTERED,
            event_id=inserted_id,
            payload_sha256=payload_hash,
            status="received",
        )

    # Existing identity — lock row briefly to compare payload digest without overwriting it.
    existing = (
        await db.execute(
            select(InternalBillingEventRecord)
            .where(
                InternalBillingEventRecord.organization_id == event.organization_id,
                InternalBillingEventRecord.environment == event.environment,
                InternalBillingEventRecord.source == clean_source,
                InternalBillingEventRecord.idempotency_key == event.idempotency_key,
            )
            .with_for_update()
        )
    ).scalar_one()

    if existing.payload_sha256 != payload_hash:
        conflict_stmt = (
            pg_insert(InternalBillingEventConflictRecord)
            .values(
                id=uuid.uuid4(),
                original_event_id=existing.id,
                organization_id=existing.organization_id,
                original_payload_sha256=existing.payload_sha256,
                incoming_payload_sha256=payload_hash,
                detected_at=current_time,
                conflict_reason="payload_sha256_mismatch",
                source_reference=event.source_reference[:128],
            )
            .on_conflict_do_nothing(
                index_elements=["original_event_id", "incoming_payload_sha256"]
            )
        )
        await db.execute(conflict_stmt)
        if commit:
            await db.commit()
        else:
            await db.flush()
        return EventRegistrationResult(
            outcome=EventRegistrationOutcome.CONFLICT,
            event_id=existing.id,
            payload_sha256=existing.payload_sha256,
            status=existing.status,
            conflict_recorded=True,
        )

    orig_status = existing.status
    orig_id = existing.id
    orig_lease_exp = existing.lease_expires_at
    if commit:
        await db.commit()
    else:
        await db.flush()

    if orig_status == "applied":
        return EventRegistrationResult(
            outcome=EventRegistrationOutcome.REPLAY_APPLIED,
            event_id=orig_id,
            payload_sha256=payload_hash,
            status=orig_status,
        )
    if orig_status == "dead_letter":
        return EventRegistrationResult(
            outcome=EventRegistrationOutcome.DEAD_LETTER,
            event_id=orig_id,
            payload_sha256=payload_hash,
            status=orig_status,
        )
    if orig_status == "processing" and orig_lease_exp is not None and _ensure_utc(orig_lease_exp) > current_time:
        return EventRegistrationResult(
            outcome=EventRegistrationOutcome.IN_PROGRESS,
            event_id=orig_id,
            payload_sha256=payload_hash,
            status=orig_status,
        )
    return EventRegistrationResult(
        outcome=EventRegistrationOutcome.ALREADY_PENDING,
        event_id=orig_id,
        payload_sha256=payload_hash,
        status=orig_status,
    )


async def claim_next_billing_event(
    db: AsyncSession,
    *,
    lease_duration_seconds: int = DEFAULT_LEASE_DURATION_SECONDS,
    organization_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> ClaimedBillingEvent | None:
    """Atomically claim one eligible event using `FOR UPDATE SKIP LOCKED`."""
    if (
        isinstance(lease_duration_seconds, bool)
        or not isinstance(lease_duration_seconds, int)
        or lease_duration_seconds < MIN_LEASE_DURATION_SECONDS
        or lease_duration_seconds > MAX_LEASE_DURATION_SECONDS
    ):
        raise BillingLifecycleValidationError(
            f"lease_duration_seconds must be within {MIN_LEASE_DURATION_SECONDS}..{MAX_LEASE_DURATION_SECONDS}."
        )

    current_time = _ensure_utc(now)
    lease_expires_at = current_time + timedelta(seconds=lease_duration_seconds)
    fresh_token = uuid.uuid4()

    eligible = or_(
        InternalBillingEventRecord.status == "received",
        and_(
            InternalBillingEventRecord.status == "failed_retryable",
            or_(
                InternalBillingEventRecord.next_retry_at.is_(None),
                InternalBillingEventRecord.next_retry_at <= current_time,
            ),
        ),
        and_(
            InternalBillingEventRecord.status == "processing",
            InternalBillingEventRecord.lease_expires_at <= current_time,
        ),
    )

    stmt = (
        select(InternalBillingEventRecord)
        .where(eligible)
        .order_by(InternalBillingEventRecord.created_at.asc(), InternalBillingEventRecord.id.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if organization_id is not None:
        stmt = stmt.where(InternalBillingEventRecord.organization_id == organization_id)

    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None:
        return None

    row.status = "processing"
    row.lease_token = fresh_token
    row.lease_expires_at = lease_expires_at
    row.next_retry_at = None
    row.attempts = row.attempts + 1
    row.updated_at = current_time
    await db.commit()

    return ClaimedBillingEvent(
        event_id=row.id,
        organization_id=row.organization_id,
        subscription_id=row.subscription_id,
        environment=row.environment,
        source=row.source,
        idempotency_key=row.idempotency_key,
        event_type=row.event_type,
        payload_sha256=row.payload_sha256,
        lease_token=fresh_token,
        lease_expires_at=lease_expires_at,
        attempts=row.attempts,
    )


async def finalize_billing_event(
    db: AsyncSession,
    *,
    event_id: uuid.UUID,
    lease_token: uuid.UUID,
    outcome: Literal["applied", "retryable_failure", "permanent_failure"],
    error_code: str | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    base_retry_seconds: float = DEFAULT_BASE_RETRY_SECONDS,
    max_retry_seconds: float = DEFAULT_MAX_RETRY_SECONDS,
    now: datetime | None = None,
) -> FinalizationResult:
    """Finalize a claimed event strictly fenced by status, `lease_token`, and DB clock expiry."""
    current_time = _ensure_utc(now)
    pair = (
        await db.execute(
            select(InternalBillingEventRecord, func.clock_timestamp())
            .where(InternalBillingEventRecord.id == event_id)
            .with_for_update()
        )
    ).one_or_none()
    if pair is None:
        return FinalizationResult(applied=False, status="not_found", event_id=event_id, reason="event_not_found")
    row, db_now = pair
    if (
        row.status != "processing"
        or row.lease_token != lease_token
        or row.lease_expires_at is None
        or _ensure_utc(row.lease_expires_at) <= _ensure_utc(db_now)
    ):
        cur_status = row.status
        await db.rollback()
        return FinalizationResult(
            applied=False,
            status=cur_status,
            event_id=event_id,
            reason="stale_lease_fenced",
        )

    row.lease_token = None
    row.lease_expires_at = None
    row.updated_at = current_time
    safe_err = _sanitize_error_code(error_code)

    if outcome == "applied":
        row.status = "applied"
        row.processed_at = current_time
        row.next_retry_at = None
        row.last_error = None
        await db.commit()
        return FinalizationResult(applied=True, status="applied", event_id=event_id)

    if outcome == "retryable_failure" and row.attempts < max_attempts:
        delay = compute_retry_delay_seconds(
            row.attempts,
            base_seconds=base_retry_seconds,
            max_seconds=max_retry_seconds,
        )
        next_at = current_time + timedelta(seconds=delay)
        row.status = "failed_retryable"
        row.next_retry_at = next_at
        row.processed_at = None
        row.last_error = safe_err
        await db.commit()
        return FinalizationResult(
            applied=False,
            status="failed_retryable",
            event_id=event_id,
            next_retry_at=next_at,
            reason=safe_err,
        )

    # Permanent failure OR max_attempts exhausted -> dead_letter
    final_reason = safe_err or "permanent_failure"
    row.status = "dead_letter"
    row.processed_at = current_time
    row.next_retry_at = None
    row.last_error = final_reason
    await db.commit()
    return FinalizationResult(
        applied=False,
        status="dead_letter",
        event_id=event_id,
        reason=final_reason,
    )


async def execute_claimed_billing_event(
    db: AsyncSession,
    *,
    event: InternalBillingEvent,
    claimed: ClaimedBillingEvent,
    tenant: VerifiedTenantContext,
    credit_client: CreditLedgerRPCClient,
    billing_db: AsyncSession | None = None,
    session_pack_auth_token: str | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    now: datetime | None = None,
) -> FinalizationResult:
    """Execute lifecycle work for a claimed event strictly outside queue row locks."""
    if compute_event_payload_sha256(event) != claimed.payload_sha256:
        return await finalize_billing_event(
            db,
            event_id=claimed.event_id,
            lease_token=claimed.lease_token,
            outcome="permanent_failure",
            error_code="payload_sha256_mismatch",
            max_attempts=max_attempts,
            now=now,
        )

    try:
        await process_internal_billing_event(
            db,
            event=event,
            tenant=tenant,
            credit_client=credit_client,
            billing_db=billing_db,
            session_pack_auth_token=session_pack_auth_token,
        )
    except _PERMANENT_ERROR_TYPES as exc:
        return await finalize_billing_event(
            db,
            event_id=claimed.event_id,
            lease_token=claimed.lease_token,
            outcome="permanent_failure",
            error_code=_sanitize_error_code(exc),
            max_attempts=max_attempts,
            now=now,
        )
    except Exception as exc:
        return await finalize_billing_event(
            db,
            event_id=claimed.event_id,
            lease_token=claimed.lease_token,
            outcome="retryable_failure",
            error_code=_sanitize_error_code(exc),
            max_attempts=max_attempts,
            now=now,
        )

    return await finalize_billing_event(
        db,
        event_id=claimed.event_id,
        lease_token=claimed.lease_token,
        outcome="applied",
        max_attempts=max_attempts,
        now=now,
    )
