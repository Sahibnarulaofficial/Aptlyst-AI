"""Real PostgreSQL 16 tests for Stage F.5.5.4B purchased credit lifecycle.

Requires `POSTGRES_TEST_URL` pointing to a disposable PostgreSQL 16 database
migrated to Alembic head `c2d3e4f5a6b1`. Skips cleanly when unset.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.services.billing.credit_conversion import MICRO_CREDITS_PER_CREDIT
from app.services.billing.credit_ledger.contract import (
    CreditAccountRecord,
    CreditLifecycleEventRecord,
    VerifiedTenantContext,
)
from app.services.billing.purchased_credits import (
    expire_inactive_purchased_credits,
    sweep_expired_purchased_credits,
)
from app.services.billing.subscription_transitions import apply_subscription_reactivated

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping isolated PostgreSQL 16 Stage F.5.5.4B tests.",
)


@pytest.mark.asyncio
async def test_pg16_purchased_credit_10d_boundary_reactivation_and_sweep() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        now = datetime.now(timezone.utc)
        org_id, sub_id, bp_id, actor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with factory() as s:
            await s.execute(text("INSERT INTO organizations (id, name) VALUES (:id, 'F554B Org')"), {"id": org_id})
            await s.execute(
                text(
                    "INSERT INTO subscriptions "
                    "(id, organization_id, provider, provider_customer_id, merchant_account_id, "
                    "plan_tier, status, environment, current_period_start, current_period_end, inactive_since) "
                    "VALUES (:id, :org, 'razorpay', :pcid, 'default', 'starter', 'canceled', 'test', :ps, :pe, "
                    "clock_timestamp() - interval '9 days 23 hours')"
                ),
                {
                    "id": sub_id,
                    "org": org_id,
                    "pcid": f"cust_{sub_id.hex[:12]}",
                    "ps": now - timedelta(days=30),
                    "pe": now + timedelta(days=30),
                },
            )
            await s.execute(
                text(
                    "INSERT INTO organization_billing_periods "
                    "(id, organization_id, subscription_id, plan_tier, monthly_token_quota, period_start, period_end, is_active, is_blocked) "
                    "VALUES (:id, :org, :sub, 'starter', 1000000, :ps, :pe, true, false)"
                ),
                {"id": bp_id, "org": org_id, "sub": sub_id, "ps": now - timedelta(days=30), "pe": now + timedelta(days=30)},
            )
            await s.commit()

        acct = CreditAccountRecord(
            id=uuid.uuid4(),
            organization_id=org_id,
            billing_period_id=bp_id,
            pool_type="purchased",
            status="active",
            granted_credits=100 * MICRO_CREDITS_PER_CREDIT,
            consumed_credits=0,
            reserved_credits=0,
            expired_credits=0,
            absorbed_overrun_credits=0,
            created_at=now,
            updated_at=now,
        )
        ev = CreditLifecycleEventRecord(
            id=uuid.uuid4(),
            organization_id=org_id,
            credit_account_id=acct.id,
            billing_period_id=bp_id,
            pool_type="purchased",
            event_type="expired_to_closed",
            new_status="closed",
            expired_amount=acct.granted_credits,
            idempotency_key="exp_topup:pg16",
            context_fingerprint="c" * 64,
            auth_key_id="k1",
            actor_role="aptlyst_billing",
            created_at=now,
        )
        client = MagicMock()
        client.list_credit_accounts = AsyncMock(return_value=[acct])
        client.expire_inactive_purchased_account = AsyncMock(return_value=ev)

        # 1. At 9d23h -> NOT yet expired
        tenant = VerifiedTenantContext(organization_id=org_id, source="system_billing")
        async with factory() as s:
            r_early = await expire_inactive_purchased_credits(
                s,
                subscription_id=sub_id,
                organization_id=org_id,
                environment="test",
                billing_period_id=bp_id,
                actor_user_id=actor_id,
                tenant=tenant,
                credit_client=client,
            )
        assert r_early.status == "not_yet_expired"
        assert client.expire_inactive_purchased_account.await_count == 0

        # 2. Reactivate before day 10 -> clears inactive_since, cancels pending expiry
        async with factory() as s:
            re_act = await apply_subscription_reactivated(
                s,
                subscription_id=sub_id,
                organization_id=org_id,
                environment="test",
                effective_at=now + timedelta(minutes=1),
            )
        assert re_act.inactive_since is None

        # 3. Backdate past 10 days -> sweep expires purchased account
        async with factory() as s:
            await s.execute(
                text(
                    "UPDATE subscriptions "
                    "SET status = 'canceled', inactive_since = clock_timestamp() - interval '10 days 1 minute' "
                    "WHERE id = :id"
                ),
                {"id": sub_id},
            )
            await s.commit()

        async with factory() as s:
            batch = await sweep_expired_purchased_credits(
                s, actor_user_id=actor_id, credit_client=client, limit=50
            )
        assert any(getattr(item, "status", None) == "expired" for item in batch)
        assert client.expire_inactive_purchased_account.await_count == 1
    finally:
        await engine.dispose()
