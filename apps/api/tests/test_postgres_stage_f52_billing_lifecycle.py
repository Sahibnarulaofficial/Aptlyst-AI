"""Real PostgreSQL 16 idempotency test for Stage F.5.2 billing lifecycle service.

Requires `POSTGRES_TEST_URL` pointing to a disposable PostgreSQL 16 database
migrated to Alembic head `a0b1c2d3e4f9`. Skips cleanly when unset.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.services.billing.lifecycle_service import _ensure_session_allowance

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping isolated PostgreSQL 16 Stage F.5.2 tests.",
)


@pytest.mark.asyncio
async def test_pg16_concurrent_session_allowance_provisioning_is_idempotent() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        now = datetime.now(timezone.utc)
        org_id, sub_id, bp_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with factory() as seed:
            await seed.execute(text("INSERT INTO organizations (id, name) VALUES (:id, 'F52 Org')"), {"id": org_id})
            await seed.execute(
                text(
                    "INSERT INTO subscriptions "
                    "(id, organization_id, provider, provider_customer_id, merchant_account_id, "
                    "plan_tier, status, environment, current_period_start, current_period_end) "
                    "VALUES (:id, :org, 'razorpay', :pcid, 'default', 'starter', 'active', 'test', :ps, :pe)"
                ),
                {"id": sub_id, "org": org_id, "pcid": f"cust_{sub_id.hex[:12]}", "ps": now - timedelta(days=1), "pe": now + timedelta(days=30)},
            )
            await seed.execute(
                text(
                    "INSERT INTO organization_billing_periods "
                    "(id, organization_id, subscription_id, plan_tier, monthly_token_quota, period_start, period_end, is_active, is_blocked) "
                    "VALUES (:id, :org, :sub, 'starter', 1000000, :ps, :pe, true, false)"
                ),
                {"id": bp_id, "org": org_id, "sub": sub_id, "ps": now - timedelta(days=1), "pe": now + timedelta(days=30)},
            )
            await seed.commit()

        async def _provision():
            async with factory() as s:
                return await _ensure_session_allowance(
                    s,
                    organization_id=org_id,
                    billing_period_id=bp_id,
                    granted_sessions=100,
                )

        (r1, c1), (r2, c2) = await asyncio.gather(_provision(), _provision())
        assert r1.id == r2.id
        assert {c1, c2} == {True, False}

        async with factory() as verify:
            cnt = (
                await verify.execute(
                    text("SELECT count(*) FROM session_allowances WHERE organization_id = :o AND billing_period_id = :b"),
                    {"o": org_id, "b": bp_id},
                )
            ).scalar_one()
            assert cnt == 1
    finally:
        await engine.dispose()
