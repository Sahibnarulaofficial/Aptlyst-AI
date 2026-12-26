"""Offline unit tests for Stage F.5.5.3 billing event queue service."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest

from app.services.billing.event_queue_service import (
    ClaimedBillingEvent,
    compute_event_payload_sha256,
    compute_retry_delay_seconds,
    execute_claimed_billing_event,
)
from app.services.billing.credit_ledger.contract import VerifiedTenantContext
from app.services.billing.lifecycle_service import (
    BillingLifecycleTenantError,
    InternalBillingEvent,
    InternalBillingEventType,
)


def _ev(**overrides) -> InternalBillingEvent:
    base = dict(
        event_id=uuid.uuid4(),
        event_type=InternalBillingEventType.SUBSCRIPTION_ACTIVATED,
        organization_id=uuid.uuid4(),
        subscription_id=uuid.uuid4(),
        billing_period_id=uuid.uuid4(),
        plan_tier="starter",
        environment="test",
        effective_at=datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc),
        idempotency_key="evt-1",
        source_reference="src-1",
        actor_user_id=uuid.uuid4(),
        approved_monthly_sessions=100,
    )
    base.update(overrides)
    return InternalBillingEvent(**base)


def test_canonical_payload_sha256_ignores_event_id_and_tracks_business_fields() -> None:
    e1 = _ev()
    e2 = _ev(
        event_id=uuid.uuid4(),
        organization_id=e1.organization_id,
        subscription_id=e1.subscription_id,
        billing_period_id=e1.billing_period_id,
        actor_user_id=e1.actor_user_id,
    )
    e3 = _ev(
        event_id=e1.event_id,
        organization_id=e1.organization_id,
        subscription_id=e1.subscription_id,
        billing_period_id=e1.billing_period_id,
        actor_user_id=e1.actor_user_id,
        plan_tier="growth",
    )
    h1 = compute_event_payload_sha256(e1)
    assert len(h1) == 64
    assert h1 == compute_event_payload_sha256(e2)
    assert h1 != compute_event_payload_sha256(e3)


def test_retry_delay_bounds_and_jitter() -> None:
    assert compute_retry_delay_seconds(1, base_seconds=30, max_seconds=300, rng_uniform=lambda lo, hi: lo) == 15.0
    assert compute_retry_delay_seconds(1, base_seconds=30, max_seconds=300, rng_uniform=lambda lo, hi: hi) == 30.0
    assert compute_retry_delay_seconds(10, base_seconds=30, max_seconds=300, rng_uniform=lambda lo, hi: hi) == 300.0


@pytest.mark.asyncio
async def test_execute_claimed_classifies_permanent_vs_retryable_and_hash_mismatch() -> None:
    ev = _ev()
    tenant = VerifiedTenantContext(organization_id=ev.organization_id, source="system_billing")
    claimed = ClaimedBillingEvent(
        event_id=ev.event_id,
        organization_id=ev.organization_id,
        subscription_id=ev.subscription_id,
        environment="test",
        source="razorpay",
        idempotency_key=ev.idempotency_key,
        event_type=ev.event_type.value,
        payload_sha256=compute_event_payload_sha256(ev),
        lease_token=uuid.uuid4(),
        lease_expires_at=datetime(2026, 12, 26, 12, 5, 0, tzinfo=timezone.utc),
        attempts=1,
    )

    with patch("app.services.billing.event_queue_service.finalize_billing_event", new=AsyncMock()) as fin:
        # 1. Payload hash mismatch -> permanent_failure
        bad_claim = ClaimedBillingEvent(**{**claimed.__dict__, "payload_sha256": "0" * 64})
        await execute_claimed_billing_event(
            MagicMock(), event=ev, claimed=bad_claim, tenant=tenant, credit_client=MagicMock()
        )
        assert fin.call_args.kwargs["outcome"] == "permanent_failure"

        # 2. Tenant error -> permanent_failure
        with patch(
            "app.services.billing.event_queue_service.process_internal_billing_event",
            new=AsyncMock(side_effect=BillingLifecycleTenantError("tenant mismatch")),
        ):
            await execute_claimed_billing_event(
                MagicMock(), event=ev, claimed=claimed, tenant=tenant, credit_client=MagicMock()
            )
            assert fin.call_args.kwargs["outcome"] == "permanent_failure"

        # 3. Transient error -> retryable_failure
        with patch(
            "app.services.billing.event_queue_service.process_internal_billing_event",
            new=AsyncMock(side_effect=RuntimeError("db blip")),
        ):
            await execute_claimed_billing_event(
                MagicMock(), event=ev, claimed=claimed, tenant=tenant, credit_client=MagicMock()
            )
            assert fin.call_args.kwargs["outcome"] == "retryable_failure"
