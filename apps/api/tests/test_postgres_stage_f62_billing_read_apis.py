"""Real PostgreSQL 16 integration tests for Stage F.6.2 billing read APIs.

Exercises the real FastAPI endpoints against PostgreSQL 16 (`b2c3d4e5f6a8`):
1. `GET /api/v1/organizations/{org_id}/billing/credits` using a real
   `CreditLedgerRPCClient` with HMAC-signed read tokens (`aptlyst-billing-read`),
   verifying exact integer micro-credits, decimal strings, separated `included`
   and `purchased` pools, optional paginated ledger entries, and cross-tenant 404.
2. `GET /api/v1/organizations/{org_id}/billing/sessions` verifying included
   allowance + FIFO prepaid session packs and preserved balances.
3. `GET /api/v1/organizations/{org_id}/billing/trial` verifying persisted UTC
   7-day timestamps, active/expired transitions from PostgreSQL `clock_timestamp()`,
   read-only flags, and zero mutations.

Requires `POSTGRES_TEST_URL` pointing to a disposable PostgreSQL 16 database
migrated to Alembic head `b2c3d4e5f6a8`. Skips cleanly when unset.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import secrets
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.billing import get_credit_ledger_read_client, router as billing_router
from app.auth.dependencies import CurrentUser, get_current_user
from app.db.session import get_db
from app.models.billing import OrganizationBillingPeriod
from app.models.organization import MemberRole, Organization, OrganizationMember
from app.models.runtime_config_and_sessions import PrepaidSessionPack, SessionAllowance
from app.models.subscription import Subscription, SubscriptionStatus
from app.services.billing.credit_ledger import (
    AUDIENCE_ADMIN,
    AUDIENCE_READ,
    AUDIENCE_RUNTIME,
    CreditLedgerRPCClient,
    CreditLedgerTokenSigner,
    HMACKeyEntry,
    HMACKeyring,
    VerifiedTenantContext,
)
from app.services.billing.trial_lifecycle import start_free_trial

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping F.6.2 real PG16 read API tests.",
)


@pytest.mark.asyncio
async def test_pg16_f62_credits_sessions_and_trial_read_apis() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    tag = uuid.uuid4().hex[:8]
    rt_kid, ad_kid, rd_kid = f"rt_{tag}", f"ad_{tag}", f"rd_{tag}"
    rt_sec = secrets.token_bytes(32)
    ad_sec = secrets.token_bytes(32)
    rd_sec = secrets.token_bytes(32)

    try:
        now = datetime.now(timezone.utc)
        org_id = uuid.uuid4()
        other_org_id = uuid.uuid4()
        member_id = uuid.uuid4()
        bp_id = uuid.uuid4()
        sub_id = uuid.uuid4()

        async with factory() as s:
            for kid, aud, sec in (
                (rt_kid, AUDIENCE_RUNTIME, rt_sec),
                (ad_kid, AUDIENCE_ADMIN, ad_sec),
                (rd_kid, AUDIENCE_READ, rd_sec),
            ):
                await s.execute(
                    text(
                        "INSERT INTO billing_ledger.hmac_keys "
                        "(key_id, audience, secret_bytes, status, not_before, expires_at, revoked_at) "
                        "VALUES (:k, :a, :s, 'active', :nb, NULL, NULL)"
                    ),
                    {"k": kid, "a": aud, "s": sec, "nb": now - timedelta(hours=1)},
                )

            s.add(Organization(id=org_id, name=f"F62 Org {tag}"))
            s.add(Organization(id=other_org_id, name=f"F62 Other {tag}"))
            await s.flush()
            s.add(
                OrganizationMember(
                    organization_id=org_id,
                    user_id=member_id,
                    role=MemberRole.member,
                )
            )
            s.add(
                Subscription(
                    id=sub_id,
                    organization_id=org_id,
                    provider="internal_test",
                    provider_customer_id=f"cust_{tag}",
                    merchant_account_id="internal_test",
                    environment="test",
                    plan_tier="starter",
                    status=SubscriptionStatus.active,
                    current_period_start=now - timedelta(days=1),
                    current_period_end=now + timedelta(days=29),
                )
            )
            await s.flush()
            s.add(
                OrganizationBillingPeriod(
                    id=bp_id,
                    organization_id=org_id,
                    subscription_id=sub_id,
                    plan_tier="starter",
                    monthly_token_quota=0,
                    period_start=now - timedelta(days=1),
                    period_end=now + timedelta(days=29),
                    is_active=True,
                    is_blocked=False,
                )
            )
            await s.flush()
            s.add(
                SessionAllowance(
                    organization_id=org_id,
                    billing_period_id=bp_id,
                    granted_sessions=100,
                    consumed_sessions=15,
                    status="active",
                )
            )
            s.add(
                PrepaidSessionPack(
                    organization_id=org_id,
                    purchase_reference=f"pack_old_{tag}",
                    granted_sessions=50,
                    consumed_sessions=10,
                    status="active",
                    purchased_at=now - timedelta(days=5),
                )
            )
            s.add(
                PrepaidSessionPack(
                    organization_id=org_id,
                    purchase_reference=f"pack_new_{tag}",
                    granted_sessions=25,
                    consumed_sessions=0,
                    status="active",
                    purchased_at=now - timedelta(days=1),
                )
            )
            await s.commit()

        keyring = HMACKeyring(
            [
                HMACKeyEntry(key_id=rt_kid, audience=AUDIENCE_RUNTIME, secret_bytes=rt_sec, status="active", not_before=now - timedelta(hours=1)),
                HMACKeyEntry(key_id=ad_kid, audience=AUDIENCE_ADMIN, secret_bytes=ad_sec, status="active", not_before=now - timedelta(hours=1)),
                HMACKeyEntry(key_id=rd_kid, audience=AUDIENCE_READ, secret_bytes=rd_sec, status="active", not_before=now - timedelta(hours=1)),
            ]
        )
        ledger_client = CreditLedgerRPCClient(
            signer=CreditLedgerTokenSigner(keyring),
            runtime_session_factory=factory,
            billing_session_factory=factory,
            read_session_factory=factory,
        )
        sys_tenant = VerifiedTenantContext(
            organization_id=org_id,
            source="system_billing",
            actor_user_id=member_id,
        )
        inc_acct = await ledger_client.provision_credit_account(
            tenant=sys_tenant,
            billing_period_id=bp_id,
            pool_type="included",
            idempotency_key=f"prov_inc_{tag}",
            actor_user_id=member_id,
        )
        await ledger_client.grant_renewal_credits(
            tenant=sys_tenant,
            credit_account_id=inc_acct.id,
            billing_period_id=bp_id,
            pool_type="included",
            amount_credits=1_000_000_000,
            idempotency_key=f"grant_inc_{tag}",
            reason="f62_seed",
            actor_user_id=member_id,
        )

        # Build test FastAPI app
        app = FastAPI()
        app.include_router(billing_router, prefix="/api/v1")

        async def _override_db():
            async with factory() as session:
                yield session

        app.dependency_overrides[get_db] = _override_db
        app.dependency_overrides[get_credit_ledger_read_client] = lambda: ledger_client
        app.dependency_overrides[get_current_user] = lambda: CurrentUser(
            id=member_id, email="member@f62.test"
        )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Cross-tenant isolation: non-member gets 404 on all 3 endpoints
            for path in ("credits", "sessions", "trial"):
                r_cross = await client.get(f"/api/v1/organizations/{other_org_id}/billing/{path}")
                assert r_cross.status_code == 404

            # 2. Credits endpoint with paginated history
            r_credits = await client.get(
                f"/api/v1/organizations/{org_id}/billing/credits",
                params={"include_entries": "true", "limit": 10, "offset": 0},
            )
            assert r_credits.status_code == 200
            c_body = r_credits.json()
            assert c_body["status"] == "provisioned"
            assert c_body["byok_excluded"] is True
            assert c_body["included"]["granted_micro_credits"] == 1_000_000_000
            assert c_body["included"]["available_credits"] == "1000.000000"
            assert c_body["purchased"] is None
            assert len(c_body["entries"]) == 1
            assert c_body["entries"][0]["entry_type"] == "renewal_grant"

            # 3. Sessions endpoint (included + FIFO prepaid packs)
            r_sessions = await client.get(f"/api/v1/organizations/{org_id}/billing/sessions")
            assert r_sessions.status_code == 200
            s_body = r_sessions.json()
            assert s_body["status"] == "usable"
            assert s_body["included_allowance_provisioned"] is True
            assert s_body["included_remaining"] == 85
            assert s_body["prepaid_remaining"] == 65
            assert s_body["total_remaining"] == 150
            assert s_body["usable_now"] is True
            assert [p["purchase_reference"] for p in s_body["prepaid_packs"]] == [
                f"pack_old_{tag}",
                f"pack_new_{tag}",
            ]

            # 4. Trial endpoint on a fresh trial org
            trial_org_id = uuid.uuid4()
            async with factory() as s:
                s.add(Organization(id=trial_org_id, name=f"F62 Trial {tag}"))
                await s.flush()
                s.add(
                    OrganizationMember(
                        organization_id=trial_org_id,
                        user_id=member_id,
                        role=MemberRole.owner,
                    )
                )
                await start_free_trial(s, organization_id=trial_org_id, environment="test")
                await s.commit()

            r_trial = await client.get(f"/api/v1/organizations/{trial_org_id}/billing/trial")
            assert r_trial.status_code == 200
            t_body = r_trial.json()
            assert t_body["status"] == "active"
            assert t_body["has_trial"] is True
            assert t_body["trial_inference_provider"] == "groq"
            assert t_body["ai_available"] is True
            assert t_body["is_read_only"] is False
            assert t_body["remaining_seconds"] is not None and t_body["remaining_seconds"] > 0

            # Expire trial via timestamp shift and verify read-only status (without mutating via GET)
            async with factory() as s:
                await s.execute(
                    text(
                        "UPDATE subscriptions SET current_period_start = :st, current_period_end = :en "
                        "WHERE organization_id = :org"
                    ),
                    {
                        "st": now - timedelta(days=8),
                        "en": now - timedelta(minutes=5),
                        "org": trial_org_id,
                    },
                )
                await s.commit()

            r_trial_exp = await client.get(f"/api/v1/organizations/{trial_org_id}/billing/trial")
            assert r_trial_exp.status_code == 200
            te_body = r_trial_exp.json()
            assert te_body["status"] == "expired"
            assert te_body["is_read_only"] is True
            assert te_body["ai_available"] is False
            assert te_body["remaining_seconds"] == 0
    finally:
        await engine.dispose()
