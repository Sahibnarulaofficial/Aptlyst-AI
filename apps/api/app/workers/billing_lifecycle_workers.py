"""Bounded, opt-in billing lifecycle worker runners (Stage F.6.1).

Wraps the existing authoritative billing lifecycle services without duplicating
business rules or activating any recurring scheduler:
1. `run_billing_event_queue_worker_once` -> `event_queue_service`
2. `run_free_trial_expiry_worker_once` -> `trial_lifecycle.sweep_expired_free_trials`
3. `run_purchased_credit_expiry_worker_once` -> `purchased_credits.sweep_expired_purchased_credits`
4. `run_subscription_expiry_worker_once` -> `subscription_transitions`

Security & safety guarantees:
- All four worker flags default to `False` in `app.config.Settings`.
- A disabled worker returns immediately with `stop_reason='disabled'` and zero DB calls.
- Queue and purchased-credit workers fail closed if `credit_client` is missing.
- Every run is bounded by `batch_limit` (1..500) and `max_duration_seconds`
  and checks `stop_event` for graceful shutdown.
- Per-item failures are isolated so one failing org/event never blocks the batch.
- Structured logs contain counters and execution metadata only (zero secrets or PII).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import time
from typing import Callable, Literal
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.subscription import Subscription, SubscriptionStatus
from app.services.billing.credit_ledger.client import CreditLedgerRPCClient
from app.services.billing.credit_ledger.contract import VerifiedTenantContext
from app.services.billing.event_queue_service import (
    ClaimedBillingEvent,
    claim_next_billing_event,
    execute_claimed_billing_event,
)
from app.services.billing.lifecycle_service import InternalBillingEvent
from app.services.billing.purchased_credits import sweep_expired_purchased_credits
from app.services.billing.subscription_transitions import (
    apply_subscription_canceled,
    apply_subscription_expired,
)
from app.services.billing.trial_lifecycle import sweep_expired_free_trials

logger = logging.getLogger(__name__)

WorkerStopReason = Literal["disabled", "idle", "batch_limit", "time_limit", "shutdown"]


class BillingWorkerConfigError(Exception):
    """Raised when an enabled billing worker is missing required runtime dependencies."""


@dataclass(frozen=True)
class WorkerRunReport:
    worker_name: str
    execution_id: uuid.UUID
    started_at: datetime
    finished_at: datetime
    duration_seconds: float
    items_scanned: int
    items_processed: int
    items_skipped: int
    items_retried: int
    items_failed: int
    stop_reason: WorkerStopReason
    disabled: bool = False


def _resolve_bounds(
    batch_limit: int | None,
    max_duration_seconds: float | None,
) -> tuple[int, float]:
    eff_limit = settings.billing_worker_batch_limit if batch_limit is None else batch_limit
    if isinstance(eff_limit, bool) or not isinstance(eff_limit, int) or not (1 <= eff_limit <= 500):
        raise BillingWorkerConfigError("batch_limit must be an integer within 1..500.")
    eff_dur = (
        settings.billing_worker_max_duration_seconds
        if max_duration_seconds is None
        else max_duration_seconds
    )
    if isinstance(eff_dur, bool) or eff_dur <= 0.0 or eff_dur > 3600.0:
        raise BillingWorkerConfigError("max_duration_seconds must be within (0, 3600].")
    return eff_limit, float(eff_dur)


def _log_report(report: WorkerRunReport) -> WorkerRunReport:
    logger.info(
        "billing_worker.completed worker=%s exec_id=%s scanned=%d processed=%d "
        "skipped=%d retried=%d failed=%d stop_reason=%s duration_s=%.3f",
        report.worker_name,
        report.execution_id,
        report.items_scanned,
        report.items_processed,
        report.items_skipped,
        report.items_retried,
        report.items_failed,
        report.stop_reason,
        report.duration_seconds,
    )
    return report


def _disabled_report(worker_name: str) -> WorkerRunReport:
    now = datetime.now(timezone.utc)
    return _log_report(
        WorkerRunReport(
            worker_name=worker_name,
            execution_id=uuid.uuid4(),
            started_at=now,
            finished_at=now,
            duration_seconds=0.0,
            items_scanned=0,
            items_processed=0,
            items_skipped=0,
            items_retried=0,
            items_failed=0,
            stop_reason="disabled",
            disabled=True,
        )
    )


async def run_billing_event_queue_worker_once(
    db: AsyncSession,
    *,
    event_resolver: Callable[[ClaimedBillingEvent], InternalBillingEvent],
    tenant_factory: Callable[[ClaimedBillingEvent], VerifiedTenantContext] | None = None,
    credit_client: CreditLedgerRPCClient | None = None,
    organization_id: uuid.UUID | None = None,
    batch_limit: int | None = None,
    max_duration_seconds: float | None = None,
    stop_event: asyncio.Event | None = None,
) -> WorkerRunReport:
    """Claim and process a bounded batch from `internal_billing_events`."""
    worker_name = "billing_event_queue"
    if settings.billing_event_queue_worker_enabled is not True:
        return _disabled_report(worker_name)
    if credit_client is None:
        raise BillingWorkerConfigError(
            "credit_client (with billing role & HMAC signer) is required for billing_event_queue worker."
        )

    eff_limit, eff_dur = _resolve_bounds(batch_limit, max_duration_seconds)
    exec_id = uuid.uuid4()
    started_at = datetime.now(timezone.utc)
    t0 = time.monotonic()

    scanned = processed = skipped = retried = failed = 0
    stop_reason: WorkerStopReason = "idle"

    while scanned < eff_limit:
        if stop_event is not None and stop_event.is_set():
            stop_reason = "shutdown"
            break
        if (time.monotonic() - t0) >= eff_dur:
            stop_reason = "time_limit"
            break

        claimed = await claim_next_billing_event(db, organization_id=organization_id)
        if claimed is None:
            stop_reason = "idle"
            break

        scanned += 1
        try:
            event = event_resolver(claimed)
            tenant = (
                tenant_factory(claimed)
                if tenant_factory is not None
                else VerifiedTenantContext(organization_id=claimed.organization_id, source="system_billing")
            )
            fin = await execute_claimed_billing_event(
                db,
                event=event,
                claimed=claimed,
                tenant=tenant,
                credit_client=credit_client,
            )
            if fin.status == "processed":
                processed += 1
            elif fin.status == "pending":
                retried += 1
            elif fin.status == "dead_letter":
                failed += 1
            else:
                skipped += 1
        except Exception:
            await db.rollback()
            failed += 1
            logger.warning(
                "billing_worker.item_failed worker=%s exec_id=%s event_id=%s",
                worker_name,
                exec_id,
                claimed.event_id,
            )
    else:
        stop_reason = "batch_limit"

    finished_at = datetime.now(timezone.utc)
    return _log_report(
        WorkerRunReport(
            worker_name=worker_name,
            execution_id=exec_id,
            started_at=started_at,
            finished_at=finished_at,
            duration_seconds=time.monotonic() - t0,
            items_scanned=scanned,
            items_processed=processed,
            items_skipped=skipped,
            items_retried=retried,
            items_failed=failed,
            stop_reason=stop_reason,
        )
    )


async def run_free_trial_expiry_worker_once(
    db: AsyncSession,
    *,
    batch_limit: int | None = None,
    max_duration_seconds: float | None = None,
    stop_event: asyncio.Event | None = None,
) -> WorkerRunReport:
    """Run one bounded free-trial expiry sweep via `trial_lifecycle.sweep_expired_free_trials`."""
    worker_name = "free_trial_expiry"
    if settings.free_trial_expiry_worker_enabled is not True:
        return _disabled_report(worker_name)

    eff_limit, _ = _resolve_bounds(batch_limit, max_duration_seconds)
    exec_id = uuid.uuid4()
    started_at = datetime.now(timezone.utc)
    t0 = time.monotonic()

    if stop_event is not None and stop_event.is_set():
        return _log_report(
            WorkerRunReport(
                worker_name=worker_name,
                execution_id=exec_id,
                started_at=started_at,
                finished_at=datetime.now(timezone.utc),
                duration_seconds=time.monotonic() - t0,
                items_scanned=0,
                items_processed=0,
                items_skipped=0,
                items_retried=0,
                items_failed=0,
                stop_reason="shutdown",
            )
        )

    outcomes = await sweep_expired_free_trials(db, limit=eff_limit)
    processed = skipped = failed = 0
    for item in outcomes:
        if isinstance(item, Exception):
            failed += 1
        elif getattr(item, "status", None) == "expired":
            processed += 1
        else:
            skipped += 1

    stop_reason: WorkerStopReason = "batch_limit" if len(outcomes) >= eff_limit else "idle"
    return _log_report(
        WorkerRunReport(
            worker_name=worker_name,
            execution_id=exec_id,
            started_at=started_at,
            finished_at=datetime.now(timezone.utc),
            duration_seconds=time.monotonic() - t0,
            items_scanned=len(outcomes),
            items_processed=processed,
            items_skipped=skipped,
            items_retried=0,
            items_failed=failed,
            stop_reason=stop_reason,
        )
    )


async def run_purchased_credit_expiry_worker_once(
    db: AsyncSession,
    *,
    actor_user_id: uuid.UUID,
    credit_client: CreditLedgerRPCClient | None = None,
    batch_limit: int | None = None,
    max_duration_seconds: float | None = None,
    stop_event: asyncio.Event | None = None,
) -> WorkerRunReport:
    """Run one bounded purchased-credit expiry sweep via `purchased_credits.sweep_expired_purchased_credits`."""
    worker_name = "purchased_credit_expiry"
    if settings.purchased_credit_expiry_worker_enabled is not True:
        return _disabled_report(worker_name)
    if credit_client is None:
        raise BillingWorkerConfigError(
            "credit_client (with billing role & HMAC signer) is required for purchased_credit_expiry worker."
        )

    eff_limit, _ = _resolve_bounds(batch_limit, max_duration_seconds)
    exec_id = uuid.uuid4()
    started_at = datetime.now(timezone.utc)
    t0 = time.monotonic()

    if stop_event is not None and stop_event.is_set():
        return _log_report(
            WorkerRunReport(
                worker_name=worker_name,
                execution_id=exec_id,
                started_at=started_at,
                finished_at=datetime.now(timezone.utc),
                duration_seconds=time.monotonic() - t0,
                items_scanned=0,
                items_processed=0,
                items_skipped=0,
                items_retried=0,
                items_failed=0,
                stop_reason="shutdown",
            )
        )

    outcomes = await sweep_expired_purchased_credits(
        db,
        actor_user_id=actor_user_id,
        credit_client=credit_client,
        limit=eff_limit,
    )
    processed = skipped = failed = 0
    for item in outcomes:
        if isinstance(item, Exception):
            failed += 1
        elif getattr(item, "status", None) == "expired":
            processed += 1
        else:
            skipped += 1

    stop_reason: WorkerStopReason = "batch_limit" if len(outcomes) >= eff_limit else "idle"
    return _log_report(
        WorkerRunReport(
            worker_name=worker_name,
            execution_id=exec_id,
            started_at=started_at,
            finished_at=datetime.now(timezone.utc),
            duration_seconds=time.monotonic() - t0,
            items_scanned=len(outcomes),
            items_processed=processed,
            items_skipped=skipped,
            items_retried=0,
            items_failed=failed,
            stop_reason=stop_reason,
        )
    )


async def run_subscription_expiry_worker_once(
    db: AsyncSession,
    *,
    batch_limit: int | None = None,
    max_duration_seconds: float | None = None,
    stop_event: asyncio.Event | None = None,
) -> WorkerRunReport:
    """Process bounded expired past-due (72h grace) and period-end canceled subscriptions."""
    worker_name = "subscription_expiry"
    if settings.subscription_expiry_worker_enabled is not True:
        return _disabled_report(worker_name)

    eff_limit, eff_dur = _resolve_bounds(batch_limit, max_duration_seconds)
    exec_id = uuid.uuid4()
    started_at = datetime.now(timezone.utc)
    t0 = time.monotonic()

    grace_window = timedelta(days=settings.billing_grace_period_days)
    rows = (
        await db.execute(
            select(
                Subscription.id,
                Subscription.organization_id,
                Subscription.environment,
                Subscription.status,
                Subscription.current_period_end,
            )
            .where(
                Subscription.plan_tier != "free",
                or_(
                    (Subscription.status == SubscriptionStatus.past_due)
                    & Subscription.past_due_since.is_not(None)
                    & (Subscription.past_due_since <= func.clock_timestamp() - grace_window),
                    (Subscription.status == SubscriptionStatus.active)
                    & (Subscription.cancel_at_period_end == True)
                    & Subscription.current_period_end.is_not(None)
                    & (Subscription.current_period_end <= func.clock_timestamp()),
                ),
            )
            .order_by(Subscription.current_period_end.asc().nullslast(), Subscription.id.asc())
            .limit(eff_limit)
        )
    ).all()
    await db.rollback()

    processed = skipped = failed = 0
    stop_reason: WorkerStopReason = "batch_limit" if len(rows) >= eff_limit else "idle"

    for sub_id, org_id, env, sub_status, period_end in rows:
        if stop_event is not None and stop_event.is_set():
            stop_reason = "shutdown"
            break
        if (time.monotonic() - t0) >= eff_dur:
            stop_reason = "time_limit"
            break
        try:
            eff_at = datetime.now(timezone.utc)
            if sub_status == SubscriptionStatus.past_due:
                tr = await apply_subscription_expired(
                    db,
                    subscription_id=sub_id,
                    organization_id=org_id,
                    environment=env,
                    effective_at=eff_at,
                )
            else:
                tr = await apply_subscription_canceled(
                    db,
                    subscription_id=sub_id,
                    organization_id=org_id,
                    environment=env,
                    effective_at=eff_at,
                )
            await db.commit()
            if getattr(tr, "transitioned", False):
                processed += 1
            else:
                skipped += 1
        except Exception:
            await db.rollback()
            failed += 1
            logger.warning(
                "billing_worker.subscription_failed worker=%s exec_id=%s sub_id=%s",
                worker_name,
                exec_id,
                sub_id,
            )

    return _log_report(
        WorkerRunReport(
            worker_name=worker_name,
            execution_id=exec_id,
            started_at=started_at,
            finished_at=datetime.now(timezone.utc),
            duration_seconds=time.monotonic() - t0,
            items_scanned=len(rows),
            items_processed=processed,
            items_skipped=skipped,
            items_retried=0,
            items_failed=failed,
            stop_reason=stop_reason,
        )
    )
