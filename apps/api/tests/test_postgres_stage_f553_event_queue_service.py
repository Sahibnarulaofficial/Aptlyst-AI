"""Real PostgreSQL 16 concurrency & recovery tests for Stage F.5.5.3 event queue.

Requires `POSTGRES_TEST_URL` pointing to a disposable PostgreSQL 16 database
migrated to Alembic head `c2d3e4f5a6b1`. Skips cleanly when unset.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.services.billing.event_queue_service import (
    EventRegistrationOutcome,
    claim_next_billing_event,
    finalize_billing_event,
    register_internal_billing_event,
)
from app.services.billing.lifecycle_service import (
    InternalBillingEvent,
    InternalBillingEventType,
)

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping isolated PostgreSQL 16 Stage F.5.5.3 tests.",
)


async def _seed_org_sub_bp(factory: async_sessionmaker[AsyncSession]) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    now = datetime.now(timezone.utc)
    org_id, sub_id, bp_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with factory() as s:
        await s.execute(text("INSERT INTO organizations (id, name) VALUES (:id, 'F553 Org')"), {"id": org_id})
        await s.execute(
            text(
                "INSERT INTO subscriptions "
                "(id, organization_id, provider, provider_customer_id, merchant_account_id, "
                "plan_tier, status, environment, current_period_start, current_period_end) "
                "VALUES (:id, :org, 'razorpay', :pcid, 'default', 'starter', 'active', 'test', :ps, :pe)"
            ),
            {"id": sub_id, "org": org_id, "pcid": f"cust_{sub_id.hex[:12]}", "ps": now - timedelta(days=1), "pe": now + timedelta(days=30)},
        )
        await s.execute(
            text(
                "INSERT INTO organization_billing_periods "
                "(id, organization_id, subscription_id, plan_tier, monthly_token_quota, period_start, period_end, is_active, is_blocked) "
                "VALUES (:id, :org, :sub, 'starter', 1000000, :ps, :pe, true, false)"
            ),
            {"id": bp_id, "org": org_id, "sub": sub_id, "ps": now - timedelta(days=1), "pe": now + timedelta(days=30)},
        )
        await s.commit()
    return org_id, sub_id, bp_id


@pytest.mark.asyncio
async def test_pg16_event_registration_conflict_concurrent_claim_reclaim_and_dead_letter() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        org_id, sub_id, bp_id = await _seed_org_sub_bp(factory)
        now = datetime.now(timezone.utc)
        ev = InternalBillingEvent(
            event_id=uuid.uuid4(),
            event_type=InternalBillingEventType.SUBSCRIPTION_ACTIVATED,
            organization_id=org_id,
            subscription_id=sub_id,
            billing_period_id=bp_id,
            plan_tier="starter",
            environment="test",
            effective_at=now,
            idempotency_key=f"f553-{uuid.uuid4().hex[:8]}",
            source_reference="src-1",
            actor_user_id=uuid.uuid4(),
        )

        # 1. Concurrent duplicate registration -> exactly 1 REGISTERED, 1 ALREADY_PENDING
        async def _reg():
            async with factory() as s:
                return await register_internal_billing_event(s, event=ev, source="razorpay", now=now)

        r1, r2 = await asyncio.gather(_reg(), _reg())
        assert {r1.outcome, r2.outcome} == {
            EventRegistrationOutcome.REGISTERED,
            EventRegistrationOutcome.ALREADY_PENDING,
        }

        # 2. Conflicting payload records audit row & never alters original event
        conflicting = InternalBillingEvent(**{**ev.model_dump(), "event_id": uuid.uuid4(), "plan_tier": "growth"})
        async with factory() as s:
            rc = await register_internal_billing_event(s, event=conflicting, source="razorpay", now=now)
        assert rc.outcome == EventRegistrationOutcome.CONFLICT
        assert rc.conflict_recorded is True
        assert rc.status == "received"

        # 3. Two concurrent workers claim -> only 1 wins due to FOR UPDATE SKIP LOCKED
        async def _claim(t: datetime):
            async with factory() as s:
                return await claim_next_billing_event(
                    s,
                    lease_duration_seconds=60,
                    organization_id=org_id,
                    now=t,
                )

        c1, c2 = await asyncio.gather(_claim(now), _claim(now))
        winners = [c for c in (c1, c2) if c is not None]
        assert len(winners) == 1
        first_claim = winners[0]
        assert first_claim.attempts == 1

        # 4. Expired lease becomes reclaimable with fresh token; stale worker is fenced
        async with factory() as s:
            reclaim = await claim_next_billing_event(
                s,
                lease_duration_seconds=60,
                organization_id=org_id,
                now=now + timedelta(seconds=120),
            )
        assert reclaim is not None
        assert reclaim.event_id == first_claim.event_id
        assert reclaim.lease_token != first_claim.lease_token
        assert reclaim.attempts == 2

        async with factory() as s:
            stale_fin = await finalize_billing_event(
                s,
                event_id=first_claim.event_id,
                lease_token=first_claim.lease_token,
                outcome="applied",
                now=now + timedelta(seconds=125),
            )
        assert stale_fin.applied is False
        assert stale_fin.reason == "stale_lease_fenced"

        # 5. Finalize retryable -> max_attempts=2 -> dead_letter
        async with factory() as s:
            dl = await finalize_billing_event(
                s,
                event_id=reclaim.event_id,
                lease_token=reclaim.lease_token,
                outcome="retryable_failure",
                error_code="TransientDBError",
                max_attempts=2,
                now=now + timedelta(seconds=130),
            )
        assert dl.status == "dead_letter"
        assert dl.applied is False

        # 6. Expired but NOT-yet-reclaimed lease cannot finalize (uses DB clock_timestamp(), ignores skewed worker clock)
        exp_ev = InternalBillingEvent(
            event_id=uuid.uuid4(),
            event_type=InternalBillingEventType.SUBSCRIPTION_ACTIVATED,
            organization_id=org_id,
            subscription_id=sub_id,
            billing_period_id=bp_id,
            plan_tier="starter",
            environment="test",
            effective_at=now,
            idempotency_key=f"f553-exp-{uuid.uuid4().hex[:8]}",
            source_reference="src-exp",
            actor_user_id=uuid.uuid4(),
        )
        async with factory() as s:
            await register_internal_billing_event(s, event=exp_ev, source="razorpay", now=now)
        async with factory() as s:
            exp_claim = await claim_next_billing_event(
                s, lease_duration_seconds=60, organization_id=org_id, now=now
            )
        assert exp_claim is not None
        # Backdate lease_expires_at in DB to 5s before DB clock_timestamp() WITHOUT reclaiming
        async with factory() as s:
            await s.execute(
                text(
                    "UPDATE internal_billing_events "
                    "SET lease_expires_at = clock_timestamp() - interval '5 seconds' "
                    "WHERE id = :id"
                ),
                {"id": exp_claim.event_id},
            )
            await s.commit()
        async with factory() as s:
            # Even with matching lease_token and skewed worker `now` 1 hour in the past, DB clock fences it!
            exp_fin = await finalize_billing_event(
                s,
                event_id=exp_claim.event_id,
                lease_token=exp_claim.lease_token,
                outcome="applied",
                now=now - timedelta(hours=1),
            )
        assert exp_fin.applied is False
        assert exp_fin.reason == "stale_lease_fenced"
        assert exp_fin.status == "processing"
    finally:
        await engine.dispose()
