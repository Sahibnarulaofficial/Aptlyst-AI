"""PostgreSQL leased-worker foundation for Knowledge Management ingestion (Stage G.3.4.2).

Follows the exact repository pattern from `razorpay_webhook_worker.py`:
- Atomic job claim using `SELECT ... FOR UPDATE SKIP LOCKED`.
- Claim transaction commits immediately so NO DB lock is held during external calls.
- Lease ownership fencing token (`lease_owner` + unexpired `lease_expires_at`) verified
  under row lock before renewing or recording outcome.
- Bounded exponential backoff retries and explicit terminal failure.
- Appends immutable rows to `knowledge_ingestion_events` (never UPDATE/DELETE).
- Redacts secrets and private object keys from error summaries and logs.

Does NOT implement PDF parsing, malware scanning, website crawling, or live embedding calls.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import re
import uuid

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.knowledge import (
    KnowledgeIngestionEvent,
    KnowledgeIngestionJob,
    KnowledgeJobStatus,
    KnowledgeJobType,
)
from app.services.embeddings.base import redact_embedding_error

logger = logging.getLogger("app.services.knowledge_worker")

DEFAULT_LEASE_DURATION_SECONDS: int = 60
RETRY_BACKOFF_SECONDS: tuple[int, ...] = (5, 15, 45, 120)

_OBJECT_KEY_PATTERN = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}/"
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}/"
    r"[^\s,;'\"]+"
)


class StaleKnowledgeLeaseError(RuntimeError):
    """Raised when a worker attempts to mutate a job whose lease expired or belongs to another worker."""


class KnowledgeJobRetryableError(RuntimeError):
    """Explicit retryable handler error."""


class KnowledgeJobPermanentError(RuntimeError):
    """Explicit non-retryable terminal handler error."""


def sanitize_knowledge_error(raw: str) -> str:
    """Redact API keys, auth headers, and private Storage object keys."""
    redacted = redact_embedding_error(raw)
    return _OBJECT_KEY_PATTERN.sub("[REDACTED_OBJECT_KEY]", redacted)


def compute_retry_delay_seconds(attempt_count: int) -> int:
    """Deterministic bounded exponential backoff schedule."""
    if attempt_count <= 1:
        return RETRY_BACKOFF_SECONDS[0]
    idx = min(attempt_count - 1, len(RETRY_BACKOFF_SECONDS) - 1)
    return RETRY_BACKOFF_SECONDS[idx]


@dataclass(frozen=True)
class ClaimedKnowledgeJob:
    id: uuid.UUID
    organization_id: uuid.UUID
    source_id: uuid.UUID
    source_version_id: uuid.UUID
    job_type: KnowledgeJobType
    lease_owner: str
    lease_expires_at: datetime
    attempt_count: int
    max_attempts: int
    idempotency_key: str


async def claim_next_knowledge_job(
    session: AsyncSession,
    *,
    worker_id: str,
    lease_duration_seconds: int = DEFAULT_LEASE_DURATION_SECONDS,
    now: datetime | None = None,
) -> ClaimedKnowledgeJob | None:
    """Atomically claim one queued job or recover one expired lease.

    Commits the lease immediately so no DB lock is held during job execution.
    """
    if not worker_id or not worker_id.strip():
        raise ValueError("worker_id must be non-empty.")

    current_time = now or datetime.now(timezone.utc)
    lease_until = current_time + timedelta(seconds=lease_duration_seconds)

    stmt = (
        select(KnowledgeIngestionJob)
        .where(
            or_(
                and_(
                    KnowledgeIngestionJob.status == KnowledgeJobStatus.queued,
                    KnowledgeIngestionJob.next_run_at <= current_time,
                ),
                and_(
                    KnowledgeIngestionJob.status.in_(
                        (KnowledgeJobStatus.leased, KnowledgeJobStatus.running)
                    ),
                    KnowledgeIngestionJob.lease_expires_at.is_not(None),
                    KnowledgeIngestionJob.lease_expires_at < current_time,
                ),
            )
        )
        .order_by(KnowledgeIngestionJob.next_run_at.asc(), KnowledgeIngestionJob.created_at.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
    )

    result = await session.execute(stmt)
    job = result.scalar_one_or_none()
    if job is None:
        return None

    was_recovery = job.status in (KnowledgeJobStatus.leased, KnowledgeJobStatus.running)
    if was_recovery:
        job.attempt_count += 1
        if job.attempt_count >= job.max_attempts:
            job.status = KnowledgeJobStatus.failed
            job.lease_owner = None
            job.lease_expires_at = None
            job.last_error_safe = (
                "Job exceeded maximum retry attempts after repeated lease expirations."
            )
            session.add(
                KnowledgeIngestionEvent(
                    organization_id=job.organization_id,
                    job_id=job.id,
                    event_type="failed_terminal",
                    message="Job failed permanently after lease expiration exhausted retries",
                    details_safe={
                        "attempt_count": job.attempt_count,
                        "max_attempts": job.max_attempts,
                    },
                )
            )
            await session.commit()
            logger.warning(
                "Knowledge job terminated after repeated lease expirations",
                extra={
                    "worker_id": worker_id,
                    "job_id": str(job.id),
                    "attempt_count": job.attempt_count,
                },
            )
            return None

    job.status = KnowledgeJobStatus.leased
    job.lease_owner = worker_id
    job.lease_expires_at = lease_until

    session.add(
        KnowledgeIngestionEvent(
            organization_id=job.organization_id,
            job_id=job.id,
            event_type="lease_recovered" if was_recovery else "lease_claimed",
            message="Recovered expired lease" if was_recovery else "Job claimed by worker",
            details_safe={"attempt_count": job.attempt_count},
        )
    )
    await session.commit()

    return ClaimedKnowledgeJob(
        id=job.id,
        organization_id=job.organization_id,
        source_id=job.source_id,
        source_version_id=job.source_version_id,
        job_type=job.job_type,
        lease_owner=worker_id,
        lease_expires_at=lease_until,
        attempt_count=job.attempt_count,
        max_attempts=job.max_attempts,
        idempotency_key=job.idempotency_key,
    )


async def _load_fenced_job(
    session: AsyncSession,
    *,
    job_id: uuid.UUID,
    worker_id: str,
    now: datetime,
) -> KnowledgeIngestionJob:
    result = await session.execute(
        select(KnowledgeIngestionJob)
        .where(KnowledgeIngestionJob.id == job_id)
        .with_for_update()
    )
    job = result.scalar_one_or_none()
    if job is None:
        raise StaleKnowledgeLeaseError("Job no longer exists.")
    if job.status not in (KnowledgeJobStatus.leased, KnowledgeJobStatus.running):
        raise StaleKnowledgeLeaseError(f"Job is no longer leased (status={job.status.value}).")
    if job.lease_owner != worker_id:
        raise StaleKnowledgeLeaseError("Job lease is owned by a different worker.")
    if job.lease_expires_at is None or job.lease_expires_at < now:
        raise StaleKnowledgeLeaseError("Job lease has expired.")
    return job


async def renew_knowledge_job_lease(
    session: AsyncSession,
    *,
    job_id: uuid.UUID,
    worker_id: str,
    lease_duration_seconds: int = DEFAULT_LEASE_DURATION_SECONDS,
    now: datetime | None = None,
) -> datetime:
    """Extend an active lease only if owned by `worker_id` and not expired."""
    current_time = now or datetime.now(timezone.utc)
    job = await _load_fenced_job(session, job_id=job_id, worker_id=worker_id, now=current_time)
    new_expiry = current_time + timedelta(seconds=lease_duration_seconds)
    job.lease_expires_at = new_expiry
    job.status = KnowledgeJobStatus.running
    await session.commit()
    return new_expiry


async def record_knowledge_job_outcome(
    session: AsyncSession,
    *,
    claimed: ClaimedKnowledgeJob,
    worker_id: str,
    success: bool,
    retryable: bool = False,
    error_message: str | None = None,
    now: datetime | None = None,
) -> KnowledgeJobStatus:
    """Verify fencing token under lock, update job status, and append immutable event."""
    current_time = now or datetime.now(timezone.utc)
    job = await _load_fenced_job(session, job_id=claimed.id, worker_id=worker_id, now=current_time)

    # Clear lease on any state transition out of leased/running.
    job.lease_owner = None
    job.lease_expires_at = None

    if success:
        job.status = KnowledgeJobStatus.completed
        job.last_error_safe = None
        event_type = "completed"
        event_msg = "Job completed successfully"
        details = {"attempt_count": job.attempt_count}
    else:
        safe_err = sanitize_knowledge_error(error_message or "Job processing failed.")
        job.attempt_count += 1
        job.last_error_safe = safe_err
        if retryable and job.attempt_count < job.max_attempts:
            delay = compute_retry_delay_seconds(job.attempt_count)
            job.status = KnowledgeJobStatus.queued
            job.next_run_at = current_time + timedelta(seconds=delay)
            event_type = "retry_scheduled"
            event_msg = "Job failed with retryable error; scheduled for retry"
            details = {"attempt_count": job.attempt_count, "retry_delay_seconds": delay}
        else:
            job.status = KnowledgeJobStatus.failed
            event_type = "failed_terminal"
            event_msg = "Job failed permanently"
            details = {"attempt_count": job.attempt_count, "max_attempts": job.max_attempts}

    session.add(
        KnowledgeIngestionEvent(
            organization_id=job.organization_id,
            job_id=job.id,
            event_type=event_type,
            message=event_msg,
            details_safe=details,
        )
    )
    await session.commit()
    return job.status


JobHandler = Callable[[ClaimedKnowledgeJob], Awaitable[None]]


class KnowledgeIngestionWorker:
    """Cooperative polling worker shell (handler injected; no live execution wired yet)."""

    def __init__(
        self,
        session_factory: Callable[[], AsyncSession],
        handler: JobHandler,
        *,
        worker_id: str | None = None,
        lease_duration_seconds: int = DEFAULT_LEASE_DURATION_SECONDS,
        heartbeat_interval_seconds: float | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.handler = handler
        self.worker_id = worker_id or f"knowledge-worker-{uuid.uuid4().hex[:12]}"
        self.lease_duration_seconds = lease_duration_seconds
        self.heartbeat_interval_seconds = (
            heartbeat_interval_seconds
            if heartbeat_interval_seconds is not None
            else max(0.01, lease_duration_seconds / 3.0)
        )
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._shutdown_requested = False

    def request_shutdown(self) -> None:
        self._shutdown_requested = True

    @property
    def shutdown_requested(self) -> bool:
        return self._shutdown_requested

    async def process_one(self) -> bool:
        """Claim and execute at most one job with active fenced lease heartbeat."""
        if self._shutdown_requested:
            return False

        async with self.session_factory() as claim_session:
            claimed = await claim_next_knowledge_job(
                claim_session,
                worker_id=self.worker_id,
                lease_duration_seconds=self.lease_duration_seconds,
                now=self.clock(),
            )
        if claimed is None:
            return False

        lease_lost = False
        lease_lost_reason: str | None = None
        handler_task = asyncio.create_task(self.handler(claimed))

        async def _heartbeat_loop() -> None:
            nonlocal lease_lost, lease_lost_reason
            while True:
                await asyncio.sleep(self.heartbeat_interval_seconds)
                try:
                    async with self.session_factory() as renew_session:
                        await renew_knowledge_job_lease(
                            renew_session,
                            job_id=claimed.id,
                            worker_id=self.worker_id,
                            lease_duration_seconds=self.lease_duration_seconds,
                            now=self.clock(),
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    lease_lost = True
                    lease_lost_reason = sanitize_knowledge_error(f"{type(exc).__name__}: {exc}")
                    logger.warning(
                        "Knowledge job lease lost during heartbeat; cancelling handler",
                        extra={
                            "worker_id": self.worker_id,
                            "job_id": str(claimed.id),
                            "reason": lease_lost_reason,
                        },
                    )
                    if not handler_task.done():
                        handler_task.cancel()
                    return

        heartbeat_task = asyncio.create_task(_heartbeat_loop())

        success = False
        retryable = False
        err_text: str | None = None
        try:
            await handler_task
            success = True
        except asyncio.CancelledError:
            if not lease_lost:
                raise
        except KnowledgeJobRetryableError as exc:
            retryable = True
            err_text = str(exc)
        except KnowledgeJobPermanentError as exc:
            retryable = False
            err_text = str(exc)
        except Exception as exc:
            retryable = False
            err_text = f"{type(exc).__name__}: {exc}"
        finally:
            if not heartbeat_task.done():
                heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass

        if lease_lost:
            logger.warning(
                "Skipping outcome recording after lease loss",
                extra={
                    "worker_id": self.worker_id,
                    "job_id": str(claimed.id),
                    "reason": lease_lost_reason,
                },
            )
            return False

        async with self.session_factory() as outcome_session:
            await record_knowledge_job_outcome(
                outcome_session,
                claimed=claimed,
                worker_id=self.worker_id,
                success=success,
                retryable=retryable,
                error_message=err_text,
                now=self.clock(),
            )
        logger.info(
            "Processed knowledge job",
            extra={
                "worker_id": self.worker_id,
                "job_id": str(claimed.id),
                "job_type": claimed.job_type.value,
                "success": success,
            },
        )
        return True
