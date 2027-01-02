"""Offline tests for Knowledge embeddings interface and leased-worker foundation (G.3.4.2)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import math
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.knowledge import (
    KnowledgeIngestionEvent,
    KnowledgeIngestionJob,
    KnowledgeJobStatus,
    KnowledgeJobType,
)
from app.services.embeddings import (
    BaseEmbeddingProvider,
    EmbeddingError,
    EmbeddingErrorCategory,
    EmbeddingRequest,
    EmbeddingResponse,
    EmbeddingTaskType,
    RECOMMENDED_EMBEDDING_DIMENSION,
    RECOMMENDED_GEMINI_EMBEDDING_MODEL,
    normalize_l2,
    redact_embedding_error,
    validate_embedding_response,
)
from app.services.knowledge_worker import (
    KnowledgeIngestionWorker,
    KnowledgeJobPermanentError,
    KnowledgeJobRetryableError,
    StaleKnowledgeLeaseError,
    claim_next_knowledge_job,
    compute_retry_delay_seconds,
    record_knowledge_job_outcome,
    renew_knowledge_job_lease,
    sanitize_knowledge_error,
)


class _StubEmbeddingProvider(BaseEmbeddingProvider):
    provider_name = "gemini"
    model_name = RECOMMENDED_GEMINI_EMBEDDING_MODEL
    output_dimension = RECOMMENDED_EMBEDDING_DIMENSION

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        vec = normalize_l2([1.0] * request.output_dimension)
        return EmbeddingResponse(
            vectors=tuple(vec for _ in request.texts),
            provider=self.provider_name,
            model=self.model_name,
            dimension=request.output_dimension,
            task_type=request.task_type,
            input_tokens=len(request.texts) * 4,
        )


def test_embedding_request_validation_and_batch_bounds() -> None:
    with pytest.raises(EmbeddingError) as exc_empty:
        EmbeddingRequest(texts=(), task_type=EmbeddingTaskType.RETRIEVAL_DOCUMENT)
    assert exc_empty.value.category == EmbeddingErrorCategory.INVALID_REQUEST
    assert exc_empty.value.retryable is False

    with pytest.raises(EmbeddingError):
        EmbeddingRequest(texts=("   ",), task_type=EmbeddingTaskType.RETRIEVAL_QUERY)

    with pytest.raises(EmbeddingError):
        EmbeddingRequest(
            texts=("a", "b", "c"),
            task_type=EmbeddingTaskType.RETRIEVAL_DOCUMENT,
            max_batch_size=2,
        )

    with pytest.raises(EmbeddingError):
        EmbeddingRequest(
            texts=("ok",),
            task_type=EmbeddingTaskType.RETRIEVAL_QUERY,
            output_dimension=0,
        )


@pytest.mark.asyncio
async def test_embedding_provider_distinguishes_document_and_query_and_normalizes() -> None:
    provider = _StubEmbeddingProvider()
    doc_resp = await provider.embed_documents(["chunk one", "chunk two"])
    assert doc_resp.task_type == EmbeddingTaskType.RETRIEVAL_DOCUMENT
    assert len(doc_resp.vectors) == 2
    assert doc_resp.dimension == 1536
    norm = math.sqrt(sum(v * v for v in doc_resp.vectors[0]))
    assert abs(norm - 1.0) < 1e-6

    q_resp = await provider.embed_query("how does billing work?")
    assert q_resp.task_type == EmbeddingTaskType.RETRIEVAL_QUERY
    assert len(q_resp.vectors) == 1


def test_embedding_response_dimension_and_task_mismatch_rejected() -> None:
    req = EmbeddingRequest(
        texts=("hello",),
        task_type=EmbeddingTaskType.RETRIEVAL_DOCUMENT,
        output_dimension=4,
    )
    bad_dim = EmbeddingResponse(
        vectors=((1.0, 0.0),),
        provider="gemini",
        model="gemini-embedding-001",
        dimension=2,
        task_type=EmbeddingTaskType.RETRIEVAL_DOCUMENT,
    )
    with pytest.raises(EmbeddingError):
        validate_embedding_response(req, bad_dim)

    bad_task = EmbeddingResponse(
        vectors=((1.0, 0.0, 0.0, 0.0),),
        provider="gemini",
        model="gemini-embedding-001",
        dimension=4,
        task_type=EmbeddingTaskType.RETRIEVAL_QUERY,
    )
    with pytest.raises(EmbeddingError):
        validate_embedding_response(req, bad_task)


def test_embedding_error_classification_and_credential_redaction() -> None:
    secret = "AIzaSySecretKeyValue1234567890abcd"
    err = EmbeddingError(
        f"upstream failed with x-goog-api-key: {secret} and key=abc123def",
        category=EmbeddingErrorCategory.RATE_LIMIT,
        status_code=429,
        secrets=(secret,),
    )
    assert err.retryable is True
    assert secret not in str(err)
    assert "abc123def" not in str(err)
    assert "[REDACTED]" in str(err)

    non_retry = EmbeddingError(
        "Authorization: Bearer sk-1234567890abcdef123456",
        category=EmbeddingErrorCategory.AUTHENTICATION,
        status_code=401,
    )
    assert non_retry.retryable is False
    assert "sk-1234567890abcdef123456" not in redact_embedding_error(str(non_retry))


def _make_job(
    *,
    status: KnowledgeJobStatus = KnowledgeJobStatus.queued,
    lease_owner: str | None = None,
    lease_expires_at: datetime | None = None,
    attempt_count: int = 0,
    max_attempts: int = 3,
) -> KnowledgeIngestionJob:
    now = datetime.now(timezone.utc)
    return KnowledgeIngestionJob(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        source_id=uuid.uuid4(),
        source_version_id=uuid.uuid4(),
        job_type=KnowledgeJobType.index_text,
        status=status,
        idempotency_key=f"idem-{uuid.uuid4().hex}",
        lease_owner=lease_owner,
        lease_expires_at=lease_expires_at,
        attempt_count=attempt_count,
        max_attempts=max_attempts,
        next_run_at=now - timedelta(seconds=1),
    )


def _mock_session_returning(obj: object | None) -> AsyncMock:
    session = AsyncMock()
    res = MagicMock()
    res.scalar_one_or_none.return_value = obj
    session.execute = AsyncMock(return_value=res)
    session.add = MagicMock()
    session.commit = AsyncMock()
    return session


@pytest.mark.asyncio
async def test_claim_commits_immediately_and_recovers_expired_lease() -> None:
    now = datetime.now(timezone.utc)
    expired_job = _make_job(
        status=KnowledgeJobStatus.running,
        lease_owner="dead-worker",
        lease_expires_at=now - timedelta(seconds=10),
        attempt_count=1,
    )
    session = _mock_session_returning(expired_job)
    claimed = await claim_next_knowledge_job(
        session, worker_id="worker-a", lease_duration_seconds=60, now=now
    )
    assert claimed is not None
    assert claimed.lease_owner == "worker-a"
    assert expired_job.status == KnowledgeJobStatus.leased
    # Attempt count increments exactly once on expired-lease recovery.
    assert expired_job.attempt_count == 2
    assert session.commit.await_count == 1
    added = session.add.call_args.args[0]
    assert isinstance(added, KnowledgeIngestionEvent)
    assert added.event_type == "lease_recovered"


@pytest.mark.asyncio
async def test_expired_lease_at_max_attempts_transitions_atomically_to_terminal_failed() -> None:
    now = datetime.now(timezone.utc)
    exhausted_job = _make_job(
        status=KnowledgeJobStatus.running,
        lease_owner="dead-worker",
        lease_expires_at=now - timedelta(seconds=5),
        attempt_count=2,
        max_attempts=3,
    )
    session = _mock_session_returning(exhausted_job)
    claimed = await claim_next_knowledge_job(
        session, worker_id="worker-b", lease_duration_seconds=60, now=now
    )
    assert claimed is None
    assert exhausted_job.status == KnowledgeJobStatus.failed
    assert exhausted_job.attempt_count == 3
    assert exhausted_job.lease_owner is None
    assert exhausted_job.lease_expires_at is None
    assert exhausted_job.last_error_safe is not None
    assert session.commit.await_count == 1
    added = session.add.call_args.args[0]
    assert isinstance(added, KnowledgeIngestionEvent)
    assert added.event_type == "failed_terminal"


@pytest.mark.asyncio
async def test_heartbeat_renews_during_long_handler_and_cleans_up() -> None:
    import asyncio

    now = datetime.now(timezone.utc)
    job = _make_job(status=KnowledgeJobStatus.queued)
    renew_count = 0

    def make_session():
        nonlocal renew_count
        s = _mock_session_returning(job)
        orig_commit = s.commit

        async def _tracking_commit():
            nonlocal renew_count
            if job.status == KnowledgeJobStatus.running:
                renew_count += 1
            await orig_commit()

        s.commit = AsyncMock(side_effect=_tracking_commit)
        return s

    @asynccontextmanager
    async def factory():
        yield make_session()

    async def slow_handler(_claimed):
        await asyncio.sleep(0.08)

    worker = KnowledgeIngestionWorker(
        factory,
        slow_handler,
        worker_id="w-hb",
        lease_duration_seconds=60,
        heartbeat_interval_seconds=0.02,
        clock=lambda: now,
    )
    assert await worker.process_one() is True
    assert renew_count >= 1
    assert job.status == KnowledgeJobStatus.completed


@pytest.mark.asyncio
async def test_heartbeat_lease_loss_cancels_handler_and_skips_outcome_recording() -> None:
    import asyncio

    now = datetime.now(timezone.utc)
    job = _make_job(status=KnowledgeJobStatus.queued)
    outcome_recorded = False
    handler_cancelled = False
    call_idx = 0

    @asynccontextmanager
    async def factory():
        nonlocal call_idx, outcome_recorded
        call_idx += 1
        if call_idx == 1:
            yield _mock_session_returning(job)
        elif call_idx == 2:
            # Simulate another worker stealing the lease during heartbeat renewal
            stolen_job = _make_job(
                status=KnowledgeJobStatus.leased,
                lease_owner="other-worker",
                lease_expires_at=now + timedelta(seconds=60),
            )
            stolen_job.id = job.id
            yield _mock_session_returning(stolen_job)
        else:
            outcome_recorded = True
            yield _mock_session_returning(job)

    async def long_handler(_claimed):
        nonlocal handler_cancelled
        try:
            await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            handler_cancelled = True
            raise

    worker = KnowledgeIngestionWorker(
        factory,
        long_handler,
        worker_id="w-lost",
        lease_duration_seconds=60,
        heartbeat_interval_seconds=0.02,
        clock=lambda: now,
    )
    assert await worker.process_one() is False
    assert handler_cancelled is True
    assert outcome_recorded is False



@pytest.mark.asyncio
async def test_stale_worker_cannot_renew_or_complete_another_workers_lease() -> None:
    now = datetime.now(timezone.utc)
    job = _make_job(
        status=KnowledgeJobStatus.leased,
        lease_owner="worker-owner",
        lease_expires_at=now + timedelta(seconds=30),
    )
    session = _mock_session_returning(job)

    with pytest.raises(StaleKnowledgeLeaseError):
        await renew_knowledge_job_lease(
            session, job_id=job.id, worker_id="worker-intruder", now=now
        )

    claimed = await claim_next_knowledge_job(
        _mock_session_returning(_make_job()), worker_id="worker-intruder", now=now
    )
    assert claimed is not None
    with pytest.raises(StaleKnowledgeLeaseError):
        await record_knowledge_job_outcome(
            session,
            claimed=claimed,
            worker_id="worker-intruder",
            success=True,
            now=now,
        )


@pytest.mark.asyncio
async def test_retry_scheduling_and_terminal_failure() -> None:
    assert compute_retry_delay_seconds(1) == 5
    assert compute_retry_delay_seconds(2) == 15
    assert compute_retry_delay_seconds(3) == 45
    assert compute_retry_delay_seconds(9) == 120

    now = datetime.now(timezone.utc)
    job = _make_job(
        status=KnowledgeJobStatus.queued,
        attempt_count=0,
        max_attempts=2,
    )
    claimed = await claim_next_knowledge_job(_mock_session_returning(job), worker_id="w1", now=now)
    assert claimed is not None

    # 1st retryable failure -> queued with backoff
    s1 = _mock_session_returning(job)
    st1 = await record_knowledge_job_outcome(
        s1,
        claimed=claimed,
        worker_id="w1",
        success=False,
        retryable=True,
        error_message=f"rate limit key=secret {uuid.uuid4()}/{uuid.uuid4()}/{uuid.uuid4()}.pdf",
        now=now,
    )
    assert st1 == KnowledgeJobStatus.queued
    assert job.attempt_count == 1
    assert "secret" not in (job.last_error_safe or "")
    assert "[REDACTED_OBJECT_KEY]" in (job.last_error_safe or "")

    # 2nd failure hits max_attempts -> terminal failed
    job.status = KnowledgeJobStatus.leased
    job.lease_owner = "w1"
    job.lease_expires_at = now + timedelta(seconds=30)
    s2 = _mock_session_returning(job)
    st2 = await record_knowledge_job_outcome(
        s2,
        claimed=claimed,
        worker_id="w1",
        success=False,
        retryable=True,
        error_message="still failing",
        now=now,
    )
    assert st2 == KnowledgeJobStatus.failed
    assert job.lease_owner is None


def test_sanitize_knowledge_error_redacts_object_keys() -> None:
    key = f"{uuid.uuid4()}/{uuid.uuid4()}/{uuid.uuid4()}.pdf"
    cleaned = sanitize_knowledge_error(f"failed to read {key} with AIzaSySecretKeyValue1234567890abcd")
    assert key not in cleaned
    assert "[REDACTED_OBJECT_KEY]" in cleaned
    assert "[REDACTED]" in cleaned


@pytest.mark.asyncio
async def test_worker_respects_graceful_shutdown_and_error_classification() -> None:
    now = datetime.now(timezone.utc)
    job = _make_job(status=KnowledgeJobStatus.queued)
    sessions = [_mock_session_returning(job), _mock_session_returning(job)]

    @asynccontextmanager
    async def factory():
        yield sessions.pop(0)

    async def failing_handler(_claimed):
        raise KnowledgeJobRetryableError("temporary 429")

    worker = KnowledgeIngestionWorker(factory, failing_handler, worker_id="w-test", clock=lambda: now)
    assert await worker.process_one() is True
    assert job.status == KnowledgeJobStatus.queued
    assert job.attempt_count == 1

    # Graceful shutdown stops claiming new work
    worker.request_shutdown()
    assert await worker.process_one() is False

    # Permanent error transitions directly to failed
    job2 = _make_job(status=KnowledgeJobStatus.queued)
    sessions2 = [_mock_session_returning(job2), _mock_session_returning(job2)]

    @asynccontextmanager
    async def factory2():
        yield sessions2.pop(0)

    async def perm_handler(_claimed):
        raise KnowledgeJobPermanentError("malware scan rejected")

    worker2 = KnowledgeIngestionWorker(factory2, perm_handler, worker_id="w-test2", clock=lambda: now)
    assert await worker2.process_one() is True
    assert job2.status == KnowledgeJobStatus.failed


def test_normalize_l2_rejects_empty_nan_inf_bool_and_zero_norm() -> None:
    for bad in (
        [],
        [0.0, 0.0, 0.0],
        [float("nan"), 1.0],
        [float("inf"), 0.0],
        [float("-inf"), 0.0],
        [True, 1.0],
    ):
        with pytest.raises(EmbeddingError) as exc_info:
            normalize_l2(bad)  # type: ignore[arg-type]
        assert exc_info.value.category == EmbeddingErrorCategory.MALFORMED_RESPONSE
        assert exc_info.value.retryable is False

