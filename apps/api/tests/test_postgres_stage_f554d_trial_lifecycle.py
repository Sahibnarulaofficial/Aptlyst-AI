"""Direct real PostgreSQL 16 integration tests for Stage F.5.5.4D free-trial lifecycle.

Verifies against real PostgreSQL 16:
1. Authoritative 7-day trial creation (no payment method, no invented quota).
2. Duplicate trial creation prevented (sequential and concurrent).
3. Trial active before expiry; expired at exact 7-day boundary.
4. Expiry processing idempotency and historical record preservation (`paused` + `inactive_since`).
5. Concurrent expiry workers serialize cleanly via `FOR UPDATE`.
6. Expired trial cannot start new AI inference via `resolve_organization_llm_entitlement`
   (returns `BLOCKED` with `TRIAL_EXPIRED` / `SUBSCRIPTION_INACTIVE`).
7. Expired trial dashboard stays readable while mutations are blocked server-side.
8. Paid subscription activation takes strict precedence over expired trial state;
   delayed expiry worker never deactivates a valid paid subscription.
9. Cross-tenant access rejection and transaction rollback safety.

Requires `POSTGRES_TEST_URL` pointing to a disposable PostgreSQL 16 database
migrated to Alembic head `f5a6b7c8d9e4`. Skips cleanly when unset.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.services.billing.trial_lifecycle import (
    FREE_TRIAL_DURATION_DAYS,
    TrialAlreadyExistsError,
    TrialEntitlementRequiredError,
    expire_free_trial,
    require_dashboard_mutation_entitlement,
    resolve_dashboard_access,
    start_free_trial,
    sweep_expired_free_trials,
)
from app.services.llm.entitlements import (
    EntitlementBlockReason,
    InferenceEntitlementMode,
    TrialCreditStatus,
    resolve_organization_llm_entitlement,
)

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping direct PG16 Stage F.5.5.4D tests.",
)


async def _seed_org(factory, name: str) -> uuid.UUID:
    org_id = uuid.uuid4()
    async with factory() as s:
        await s.execute(
            text("INSERT INTO public.organizations (id, name) VALUES (:id, :name)"),
            {"id": org_id, "name": name},
        )
        await s.commit()
    return org_id


@pytest.mark.asyncio
async def test_pg16_trial_creation_duplicate_concurrency_and_rollback() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        org_id = await _seed_org(factory, "F554D Trial Org")

        # 1. Rollback safety
        async with factory() as s:
            await start_free_trial(s, organization_id=org_id, environment="test")
            await s.rollback()
        async with factory() as s:
            cnt = (
                await s.execute(
                    text("SELECT count(*) FROM public.subscriptions WHERE organization_id = :o"),
                    {"o": org_id},
                )
            ).scalar_one()
            assert cnt == 0

        # 2. Concurrent trial creation -> exactly one succeeds, others raise TrialAlreadyExistsError
        async def try_start() -> str:
            async with factory() as s:
                try:
                    res = await start_free_trial(s, organization_id=org_id, environment="test")
                    await s.commit()
                    assert (res.trial_ends_at - res.trial_started_at) == timedelta(days=FREE_TRIAL_DURATION_DAYS)
                    assert res.billing_period.monthly_token_quota == 0
                    assert res.subscription.provider == "internal_trial"
                    return "created"
                except TrialAlreadyExistsError:
                    await s.rollback()
                    return "duplicate"

        outcomes = await asyncio.gather(*(try_start() for _ in range(4)))
        assert outcomes.count("created") == 1
        assert outcomes.count("duplicate") == 3

        # 3. Sequential duplicate also rejected
        async with factory() as s:
            with pytest.raises(TrialAlreadyExistsError):
                await start_free_trial(s, organization_id=org_id, environment="test")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pg16_trial_expiry_inference_block_read_only_and_paid_precedence() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        org_id = await _seed_org(factory, "F554D Expiry Org")
        other_org_id = await _seed_org(factory, "F554D Other Org")
        t0 = datetime.now(timezone.utc) - timedelta(days=8)

        async with factory() as s:
            started = await start_free_trial(s, organization_id=org_id, environment="test", now=t0)
            await s.commit()
        trial_end = started.trial_ends_at

        # 1. Immediately before expiry -> TRIAL_GROQ allowed & dashboard mutable
        async with factory() as s:
            ent_before = await resolve_organization_llm_entitlement(
                s,
                organization_id=org_id,
                expected_tenant_org_id=org_id,
                trial_credit_status=TrialCreditStatus.AVAILABLE,
                now=trial_end - timedelta(seconds=1),
            )
            assert ent_before.mode == InferenceEntitlementMode.TRIAL_GROQ
            assert ent_before.permitted_providers == frozenset({"groq"})

        # 2. Cross-tenant mismatch blocked
        async with factory() as s:
            ent_cross = await resolve_organization_llm_entitlement(
                s,
                organization_id=org_id,
                expected_tenant_org_id=other_org_id,
                trial_credit_status=TrialCreditStatus.AVAILABLE,
                now=trial_end - timedelta(seconds=1),
            )
            assert ent_cross.mode == InferenceEntitlementMode.BLOCKED
            assert ent_cross.block_reason == EntitlementBlockReason.TENANT_MISMATCH

        # 3. At expiry boundary -> inference blocked even before worker runs
        async with factory() as s:
            ent_at = await resolve_organization_llm_entitlement(
                s,
                organization_id=org_id,
                expected_tenant_org_id=org_id,
                trial_credit_status=TrialCreditStatus.AVAILABLE,
                now=trial_end,
            )
            assert ent_at.mode == InferenceEntitlementMode.BLOCKED
            assert ent_at.block_reason == EntitlementBlockReason.TRIAL_EXPIRED

        # 4. Concurrent expiry workers serialize cleanly (1 expired, 1 already_expired)
        async def run_exp() -> str:
            async with factory() as s:
                res = await expire_free_trial(s, organization_id=org_id, environment="test")
                await s.commit()
                return res.status

        exp_outcomes = await asyncio.gather(run_exp(), run_exp())
        assert sorted(exp_outcomes) == ["already_expired", "expired"]

        # 5. Historical record preserved as paused (not canceled -> isolated from F.5.5.4B sweeps)
        async with factory() as s:
            sub_row = (
                await s.execute(
                    text("SELECT status::text, inactive_since FROM public.subscriptions WHERE id = :id"),
                    {"id": started.subscription.id},
                )
            ).one()
            assert sub_row[0] == "paused"
            assert sub_row[1] is not None

        # 6. Dashboard remains readable; protected mutation blocked
        async with factory() as s:
            d = await resolve_dashboard_access(s, organization_id=org_id, environment="test")
            assert (d.can_read, d.can_mutate, d.is_read_only) == (True, False, True)
            with pytest.raises(TrialEntitlementRequiredError):
                await require_dashboard_mutation_entitlement(s, organization_id=org_id, environment="test")

        # 7. Separate valid paid subscription takes strict precedence; delayed expiry leaves it untouched
        now = datetime.now(timezone.utc)
        paid_sub_id = uuid.uuid4()
        async with factory() as s:
            await s.execute(
                text(
                    "INSERT INTO public.subscriptions "
                    "(id, organization_id, provider, provider_customer_id, merchant_account_id, "
                    "plan_tier, status, environment, current_period_start, current_period_end) "
                    "VALUES (:id, :org, 'razorpay', :pcid, 'default', 'starter', 'active', 'test', :ps, :pe)"
                ),
                {
                    "id": paid_sub_id,
                    "org": org_id,
                    "pcid": f"cust_{paid_sub_id.hex[:12]}",
                    "ps": now - timedelta(minutes=5),
                    "pe": now + timedelta(days=30),
                },
            )
            await s.commit()

        async with factory() as s:
            d_paid = await resolve_dashboard_access(s, organization_id=org_id, environment="test", now=now)
            assert (d_paid.can_read, d_paid.can_mutate, d_paid.is_paid, d_paid.is_read_only) == (
                True, True, True, False
            )
            exp_paid = await expire_free_trial(s, organization_id=org_id, environment="test", now=now)
            assert exp_paid.status == "paid_subscription_active"
            paid_status = (
                await s.execute(
                    text("SELECT status::text FROM public.subscriptions WHERE id = :id"),
                    {"id": paid_sub_id},
                )
            ).scalar_one()
            assert paid_status == "active"

        # 8. Sweep worker runs safely on bounded batch
        async with factory() as s:
            batch = await sweep_expired_free_trials(s, limit=50)
            assert isinstance(batch, list)
    finally:
        await engine.dispose()
