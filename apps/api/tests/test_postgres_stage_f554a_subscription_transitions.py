"""Real PostgreSQL 16 tests for Stage F.5.5.4A subscription state transitions.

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

from app.models.subscription import SubscriptionStatus
from app.services.billing.subscription_transitions import (
    apply_subscription_canceled,
    apply_subscription_expired,
    apply_subscription_payment_failed,
    apply_subscription_reactivated,
)

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping isolated PostgreSQL 16 Stage F.5.5.4A tests.",
)


@pytest.mark.asyncio
async def test_pg16_subscription_lifecycle_grace_cancel_expire_reactivate() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        now = datetime.now(timezone.utc)
        org_id, sub_id = uuid.uuid4(), uuid.uuid4()
        async with factory() as s:
            await s.execute(text("INSERT INTO organizations (id, name) VALUES (:id, 'F554A Org')"), {"id": org_id})
            await s.execute(
                text(
                    "INSERT INTO subscriptions "
                    "(id, organization_id, provider, provider_customer_id, merchant_account_id, "
                    "plan_tier, status, environment, current_period_start, current_period_end) "
                    "VALUES (:id, :org, 'razorpay', :pcid, 'default', 'starter', 'active', 'test', :ps, :pe)"
                ),
                {
                    "id": sub_id,
                    "org": org_id,
                    "pcid": f"cust_{sub_id.hex[:12]}",
                    "ps": now - timedelta(days=1),
                    "pe": now + timedelta(days=10),
                },
            )
            await s.commit()

        # Concurrent duplicate payment failures preserve single past_due_since
        async def _fail():
            async with factory() as s:
                return await apply_subscription_payment_failed(
                    s,
                    subscription_id=sub_id,
                    organization_id=org_id,
                    environment="test",
                    effective_at=now,
                )

        r1, r2 = await asyncio.gather(_fail(), _fail())
        assert {r1.action, r2.action} == {"transitioned", "no_op_idempotent"}
        assert r1.past_due_since == r2.past_due_since

        # Backdate past_due_since past 72h -> expiry succeeds and sets inactive_since once
        async with factory() as s:
            await s.execute(
                text("UPDATE subscriptions SET past_due_since = clock_timestamp() - interval '73 hours' WHERE id = :id"),
                {"id": sub_id},
            )
            await s.commit()

        async with factory() as s:
            exp1 = await apply_subscription_expired(
                s,
                subscription_id=sub_id,
                organization_id=org_id,
                environment="test",
                effective_at=now + timedelta(minutes=1),
            )
        assert exp1.action == "transitioned"
        assert exp1.status == SubscriptionStatus.unpaid
        assert exp1.inactive_since is not None

        async with factory() as s:
            exp2 = await apply_subscription_expired(
                s,
                subscription_id=sub_id,
                organization_id=org_id,
                environment="test",
                effective_at=now + timedelta(minutes=2),
            )
        assert exp2.action == "no_op_idempotent"
        assert exp2.inactive_since == exp1.inactive_since

        # Seed valid active billing period required for reactivation from inactive status
        bp_id = uuid.uuid4()
        async with factory() as s:
            await s.execute(
                text(
                    "INSERT INTO organization_billing_periods "
                    "(id, organization_id, subscription_id, plan_tier, monthly_token_quota, period_start, period_end, is_active, is_blocked) "
                    "VALUES (:id, :org, :sub, 'starter', 1000000, :ps, :pe, true, false)"
                ),
                {
                    "id": bp_id,
                    "org": org_id,
                    "sub": sub_id,
                    "ps": now - timedelta(days=1),
                    "pe": now + timedelta(days=30),
                },
            )
            await s.commit()

        # Reactivate clears inactive_since & past_due_since, then cancel_at_period_end keeps active
        async with factory() as s:
            re_act = await apply_subscription_reactivated(
                s,
                subscription_id=sub_id,
                organization_id=org_id,
                environment="test",
                effective_at=now + timedelta(minutes=3),
            )
        assert re_act.status == SubscriptionStatus.active
        assert re_act.inactive_since is None
        assert re_act.past_due_since is None

        async with factory() as s:
            canc = await apply_subscription_canceled(
                s,
                subscription_id=sub_id,
                organization_id=org_id,
                environment="test",
                effective_at=now + timedelta(minutes=4),
            )
        assert canc.status == SubscriptionStatus.active
        assert canc.cancel_at_period_end is True
        assert canc.inactive_since is None
    finally:
        await engine.dispose()
