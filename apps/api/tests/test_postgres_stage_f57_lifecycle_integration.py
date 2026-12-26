"""Real PostgreSQL 16 integration tests for Stage F.5.7 lifecycle integration.

Verifies against real PostgreSQL 16 (`b2c3d4e5f6a8`):
1. `session_pack_purchased` dispatched through `process_internal_billing_event`
   -> real `billing_ledger.grant_prepaid_session_pack` RPC (under `aptlyst_billing`),
   with exact idempotent replay and zero Aptlyst Credit grants.
2. `setup_initial_organization` onboarding flow creates a 7-day Groq-only free
   trial (`provider='internal_trial'`, `monthly_token_quota=0`, no payment method).
3. `enforce_dashboard_mutation_access` blocks expired trial mutations (HTTP 403),
   allows active trial mutations, and allows paid subscription precedence over
   an expired trial.

Requires `POSTGRES_TEST_URL` pointing to a disposable PostgreSQL 16 database
migrated to Alembic head `b2c3d4e5f6a8`. Skips cleanly when unset.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import secrets
from unittest.mock import MagicMock
import uuid

from fastapi import HTTPException
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.organizations import setup_initial_organization
from app.auth.dependencies import CurrentUser
from app.schemas.organization import OrganizationCreate
from app.services.billing.credit_ledger.contract import VerifiedTenantContext
from app.services.billing.lifecycle_service import (
    InternalBillingEvent,
    InternalBillingEventType,
    process_internal_billing_event,
)
from app.services.billing.session_packs import sign_session_pack_grant_token
from app.services.billing.trial_lifecycle import enforce_dashboard_mutation_access

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping F.5.7 real PG16 lifecycle integration tests.",
)


@pytest.mark.asyncio
async def test_pg16_f57_session_pack_dispatch_onboarding_and_readonly_guard() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    ad_kid = f"ad_f57_{uuid.uuid4().hex[:10]}"
    ad_secret = secrets.token_bytes(32)
    try:
        now = datetime.now(timezone.utc)
        async with factory() as s:
            await s.execute(
                text(
                    "INSERT INTO billing_ledger.hmac_keys "
                    "(key_id, audience, secret_bytes, status, not_before, expires_at, revoked_at) "
                    "VALUES (:k, 'aptlyst-billing-admin', :s, 'active', :nb, NULL, NULL)"
                ),
                {"k": ad_kid, "s": ad_secret, "nb": now - timedelta(hours=1)},
            )
            await s.commit()

        # 1. Free-trial onboarding creates authoritative 7-day trial with monthly_token_quota=0
        user = CurrentUser(id=uuid.uuid4(), email="owner@f57.test", is_paid=False)
        async with factory() as s:
            org_out = await setup_initial_organization(
                body=OrganizationCreate(name="F57 Trial Org"),
                current_user=user,
                db=s,
            )
        org_id = org_out.id

        async with factory() as s:
            sub_row = (
                await s.execute(
                    text(
                        "SELECT id, provider, plan_tier, status::text, current_period_start, current_period_end "
                        "FROM public.subscriptions WHERE organization_id = :o"
                    ),
                    {"o": org_id},
                )
            ).one()
            bp_row = (
                await s.execute(
                    text(
                        "SELECT id, plan_tier, monthly_token_quota, is_active "
                        "FROM public.organization_billing_periods WHERE organization_id = :o"
                    ),
                    {"o": org_id},
                )
            ).one()
        assert (sub_row.provider, sub_row.plan_tier, sub_row.status) == ("internal_trial", "free", "trialing")
        assert (sub_row.current_period_end - sub_row.current_period_start) == timedelta(days=7)
        assert (bp_row.plan_tier, bp_row.monthly_token_quota, bp_row.is_active) == ("free", 0, True)

        # 2. Active trial passes dashboard mutation guard
        async with factory() as s:
            d_active = await enforce_dashboard_mutation_access(s, organization_id=org_id)
            assert d_active.can_mutate is True

        # 3. Expire trial -> mutation guard raises HTTP 403
        async with factory() as s:
            await s.execute(
                text(
                    "UPDATE public.subscriptions SET status = 'paused', inactive_since = clock_timestamp() "
                    "WHERE id = :id"
                ),
                {"id": sub_row.id},
            )
            await s.commit()
        async with factory() as s:
            with pytest.raises(HTTPException) as exc_info:
                await enforce_dashboard_mutation_access(s, organization_id=org_id)
            assert exc_info.value.status_code == 403

        # 4. Activate paid subscription & matching paid billing period -> takes precedence;
        #    session_pack_purchased event succeeds via RPC
        paid_sub_id = uuid.uuid4()
        paid_bp_id = uuid.uuid4()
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
            await s.execute(
                text("UPDATE public.organization_billing_periods SET is_active = false WHERE id = :id"),
                {"id": bp_row.id},
            )
            await s.execute(
                text(
                    "INSERT INTO public.organization_billing_periods "
                    "(id, organization_id, subscription_id, plan_tier, monthly_token_quota, "
                    "period_start, period_end, is_active, is_blocked) "
                    "VALUES (:id, :org, :sub, 'starter', 1000000, :ps, :pe, true, false)"
                ),
                {
                    "id": paid_bp_id,
                    "org": org_id,
                    "sub": paid_sub_id,
                    "ps": now - timedelta(minutes=5),
                    "pe": now + timedelta(days=30),
                },
            )
            await s.commit()

        async with factory() as s:
            d_paid = await enforce_dashboard_mutation_access(s, organization_id=org_id)
            assert d_paid.is_paid is True

        actor_id = user.id
        idem = f"f57-sp-{uuid.uuid4().hex[:8]}"
        ref = f"f57-ref-{uuid.uuid4().hex[:8]}"
        async with factory() as s:
            db_epoch = int(float((await s.execute(text("SELECT EXTRACT(epoch FROM clock_timestamp())"))).scalar_one()))
        tok = sign_session_pack_grant_token(
            key_id=ad_kid,
            secret_bytes=ad_secret,
            organization_id=org_id,
            subscription_id=paid_sub_id,
            billing_period_id=paid_bp_id,
            granted_sessions=150,
            idempotency_key=idem,
            purchase_reference=ref,
            actor_user_id=actor_id,
            ttl_seconds=30,
            now_epoch=db_epoch,
        )
        ev = InternalBillingEvent(
            event_id=uuid.uuid4(),
            event_type=InternalBillingEventType.SESSION_PACK_PURCHASED,
            organization_id=org_id,
            subscription_id=paid_sub_id,
            billing_period_id=paid_bp_id,
            plan_tier="starter",
            environment="test",
            effective_at=now,
            idempotency_key=idem,
            source_reference=ref,
            actor_user_id=actor_id,
            session_pack_quantity=150,
            session_pack_purchase_reference=ref,
        )
        tenant = VerifiedTenantContext(organization_id=org_id, source="system_billing")

        # Execute twice -> idempotent replay, exactly 1 pack created, zero Aptlyst Credit rows
        for _ in range(2):
            async with factory() as read_db, factory() as billing_db:
                await billing_db.execute(text("SET LOCAL ROLE aptlyst_billing"))
                res = await process_internal_billing_event(
                    read_db,
                    event=ev,
                    tenant=tenant,
                    credit_client=MagicMock(),
                    billing_db=billing_db,
                    session_pack_auth_token=tok,
                )
                await billing_db.commit()
                assert res.status == "applied"

        async with factory() as s:
            pack_cnt = (
                await s.execute(text("SELECT count(*) FROM public.prepaid_session_packs WHERE organization_id = :o"), {"o": org_id})
            ).scalar_one()
            credit_cnt = (
                await s.execute(text("SELECT count(*) FROM public.credit_accounts WHERE organization_id = :o"), {"o": org_id})
            ).scalar_one()
        assert pack_cnt == 1
        assert credit_cnt == 0
    finally:
        async with factory() as s:
            await s.execute(text("DELETE FROM billing_ledger.hmac_keys WHERE key_id = :k"), {"k": ad_kid})
            await s.commit()
        await engine.dispose()
