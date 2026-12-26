"""Real PostgreSQL 16 integration tests for Stage F.6.1 billing lifecycle workers.

Requires `POSTGRES_TEST_URL` pointing to a disposable PostgreSQL 16 database
migrated to Alembic head `b2c3d4e5f6a8`. Skips cleanly when unset.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.services.billing.trial_lifecycle import start_free_trial
from app.workers.billing_lifecycle_workers import (
    run_free_trial_expiry_worker_once,
    run_subscription_expiry_worker_once,
)

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping F.6.1 real PG16 worker tests.",
)


@pytest.mark.asyncio
async def test_pg16_free_trial_and_subscription_expiry_workers(monkeypatch) -> None:
    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        now = datetime.now(timezone.utc)
        trial_org, sub_org, active_org = [uuid.uuid4() for _ in range(3)]
        past_due_sub, active_sub = uuid.uuid4(), uuid.uuid4()

        async with factory() as s:
            for oid, label in (
                (trial_org, "F61 Trial Org"),
                (sub_org, "F61 PastDue Org"),
                (active_org, "F61 Active Org"),
            ):
                await s.execute(
                    text("INSERT INTO public.organizations (id, name) VALUES (:id, :n)"),
                    {"id": oid, "n": label},
                )
            # Expired free trial (started 8 days ago)
            await start_free_trial(s, organization_id=trial_org, environment="test", now=now - timedelta(days=8))
            # Past-due subscription past 72h grace period
            await s.execute(
                text(
                    "INSERT INTO public.subscriptions "
                    "(id, organization_id, provider, provider_customer_id, merchant_account_id, "
                    "plan_tier, status, environment, current_period_start, current_period_end, past_due_since) "
                    "VALUES (:id, :org, 'razorpay', :pcid, 'default', 'starter', 'past_due', 'test', "
                    ":ps, :pe, clock_timestamp() - interval '73 hours')"
                ),
                {
                    "id": past_due_sub,
                    "org": sub_org,
                    "pcid": f"cust_{past_due_sub.hex[:12]}",
                    "ps": now - timedelta(days=35),
                    "pe": now - timedelta(days=3),
                },
            )
            # Active subscription must NOT be touched
            await s.execute(
                text(
                    "INSERT INTO public.subscriptions "
                    "(id, organization_id, provider, provider_customer_id, merchant_account_id, "
                    "plan_tier, status, environment, current_period_start, current_period_end) "
                    "VALUES (:id, :org, 'razorpay', :pcid, 'default', 'growth', 'active', 'test', :ps, :pe)"
                ),
                {
                    "id": active_sub,
                    "org": active_org,
                    "pcid": f"cust_{active_sub.hex[:12]}",
                    "ps": now - timedelta(days=5),
                    "pe": now + timedelta(days=25),
                },
            )
            await s.commit()

        # 1. Free-trial expiry worker (disabled -> no-op; enabled -> expires trial)
        async with factory() as s:
            dis = await run_free_trial_expiry_worker_once(s, batch_limit=20)
            assert dis.disabled is True

        monkeypatch.setattr(settings, "free_trial_expiry_worker_enabled", True)
        async with factory() as s:
            rep = await run_free_trial_expiry_worker_once(s, batch_limit=20)
            assert rep.items_processed >= 1
            assert rep.items_failed == 0

        async with factory() as s:
            t_status = (
                await s.execute(
                    text("SELECT status::text FROM public.subscriptions WHERE organization_id = :o"),
                    {"o": trial_org},
                )
            ).scalar_one()
            assert t_status == "paused"

        # 2. Subscription expiry worker expires past-due sub -> unpaid with inactive_since; leaves active untouched
        monkeypatch.setattr(settings, "subscription_expiry_worker_enabled", True)
        async with factory() as s:
            s_rep = await run_subscription_expiry_worker_once(s, batch_limit=20)
            assert s_rep.items_failed == 0

        async with factory() as s:
            pd_row = (
                await s.execute(
                    text("SELECT status::text, inactive_since FROM public.subscriptions WHERE id = :id"),
                    {"id": past_due_sub},
                )
            ).one()
            act_status = (
                await s.execute(
                    text("SELECT status::text FROM public.subscriptions WHERE id = :id"),
                    {"id": active_sub},
                )
            ).scalar_one()
        assert pd_row[0] == "unpaid"
        assert pd_row[1] is not None
        assert act_status == "active"
    finally:
        await engine.dispose()
