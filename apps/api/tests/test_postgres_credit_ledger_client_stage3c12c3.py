"""PostgreSQL 16 end-to-end integration test for Stage 3C.1.2C.3 Python signer + RPC client.

Proves byte-for-byte token & schema compatibility between:
- `CreditLedgerTokenSigner` (Python)
- `CreditLedgerRPCClient` (Python async)
- Actual `billing_ledger.*` SQL RPCs in migration `f9a0b1c2d3e8` on PG16
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import secrets
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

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
from tests.postgres_api_test_helper import (
    SKIP_IF_OPTIONAL_POSTGRES,
    resolve_verified_async_pg_engine,
)

pytestmark = [SKIP_IF_OPTIONAL_POSTGRES, pytest.mark.asyncio]


async def test_pg16_python_signer_and_rpc_client_end_to_end() -> None:
    engine, _, _ = await resolve_verified_async_pg_engine()
    try:
        now = datetime.now(timezone.utc)
        rt_sec = secrets.token_bytes(32)
        ad_sec = secrets.token_bytes(32)
        rd_sec = secrets.token_bytes(32)
        keys = [
            HMACKeyEntry("c3_rt_k1", AUDIENCE_RUNTIME, rt_sec, "active", now - timedelta(hours=1)),
            HMACKeyEntry("c3_ad_k1", AUDIENCE_ADMIN, ad_sec, "active", now - timedelta(hours=1)),
            HMACKeyEntry("c3_rd_k1", AUDIENCE_READ, rd_sec, "active", now - timedelta(hours=1)),
        ]
        org_id, bp_id, actor_id, task_id = (uuid.uuid4() for _ in range(4))

        async with engine.begin() as conn:
            for k in keys:
                await conn.execute(text("DELETE FROM billing_ledger.hmac_keys WHERE key_id = :k"), {"k": k.key_id})
                await conn.execute(
                    text(
                        "INSERT INTO billing_ledger.hmac_keys "
                        "(key_id, audience, secret_bytes, status, not_before) "
                        "VALUES (:k, :a, :s, 'active', :nb)"
                    ),
                    {"k": k.key_id, "a": k.audience, "s": k.secret_bytes, "nb": k.not_before},
                )
            await conn.execute(
                text("INSERT INTO public.organizations (id, name) VALUES (:id, :name)"),
                {"id": org_id, "name": f"C3 Org {org_id}"},
            )
            await conn.execute(
                text(
                    "INSERT INTO public.organization_billing_periods "
                    "(id, organization_id, period_start, period_end, plan_tier, monthly_token_quota, is_active, is_blocked) "
                    "VALUES (:id, :org_id, :ps, :pe, 'free', 100000, true, false)"
                ),
                {"id": bp_id, "org_id": org_id, "ps": now - timedelta(days=1), "pe": now + timedelta(days=30)},
            )

        def _role_factory(pg_role: str):
            @asynccontextmanager
            async def _ctx():
                async with engine.connect() as conn:
                    tx = await conn.begin()
                    await conn.execute(text(f"SET LOCAL ROLE {pg_role}"))
                    session = AsyncSession(bind=conn, expire_on_commit=False)
                    try:
                        yield session
                        if tx.is_active:
                            await tx.commit()
                    except BaseException:
                        if tx.is_active:
                            await tx.rollback()
                        raise
                    finally:
                        await session.close()
            return _ctx

        signer = CreditLedgerTokenSigner(HMACKeyring(keys))
        client = CreditLedgerRPCClient(
            signer=signer,
            runtime_session_factory=_role_factory("aptlyst_app"),
            billing_session_factory=_role_factory("aptlyst_billing"),
            read_session_factory=_role_factory("aptlyst_app"),
        )
        tenant = VerifiedTenantContext(
            organization_id=org_id,
            source="system_billing",
            actor_user_id=actor_id,
            request_id="c3-e2e-req",
        )

        acct = await client.provision_credit_account(
            tenant=tenant, billing_period_id=bp_id, pool_type="managed_trial",
            idempotency_key="c3-prov", actor_user_id=actor_id,
        )
        assert acct.status == "active" and acct.available_credits == 0

        gt = await client.grant_trial_credits(
            tenant=tenant, credit_account_id=acct.id, billing_period_id=bp_id,
            pool_type="managed_trial", amount_credits=100, idempotency_key="c3-gt",
            reason="c3 test grant", actor_user_id=actor_id,
        )
        assert gt.amount_credits == 100

        gr = await client.grant_renewal_credits(
            tenant=tenant, credit_account_id=acct.id, billing_period_id=bp_id,
            pool_type="managed_trial", amount_credits=20, idempotency_key="c3-gr",
            reason="c3 renewal", actor_user_id=actor_id,
        )
        assert gr.amount_credits == 20

        rev = await client.reverse_ledger_entry(
            tenant=tenant, credit_account_id=acct.id, billing_period_id=bp_id,
            pool_type="managed_trial", reverses_entry_id=gr.id, idempotency_key="c3-rev",
            reason="c3 refund", actor_user_id=actor_id,
        )
        assert rev.entry_type == "reversal" and rev.amount_credits == 20

        res = await client.reserve_credits(
            tenant=tenant, credit_account_id=acct.id, billing_period_id=bp_id,
            pool_type="managed_trial", amount_credits=40, idempotency_key="c3-res",
            generation_task_id=task_id, provider="groq", model_name="m1", conversion_version="v1",
        )
        assert res.entry_type == "reserve"

        cons = await client.consume_credits(
            tenant=tenant, credit_account_id=acct.id, billing_period_id=bp_id,
            pool_type="managed_trial", amount_credits=25, idempotency_key="c3-cons",
            generation_task_id=task_id, provider="groq", model_name="m1", conversion_version="v1",
        )
        assert cons.entry_type == "consume"

        rel = await client.release_credits(
            tenant=tenant, credit_account_id=acct.id, billing_period_id=bp_id,
            pool_type="managed_trial", amount_credits=15, idempotency_key="c3-rel",
            generation_task_id=task_id, provider="groq", model_name="m1", conversion_version="v1",
        )
        assert rel.entry_type == "release"

        ovr = await client.record_overrun(
            tenant=tenant, credit_account_id=acct.id, billing_period_id=bp_id,
            pool_type="managed_trial", amount_credits=3, idempotency_key="c3-ovr",
            generation_task_id=task_id, provider="groq", model_name="m1", conversion_version="v1",
        )
        assert ovr.entry_type == "overrun"

        entries = await client.list_credit_ledger_entries(
            tenant=tenant, credit_account_id=acct.id, billing_period_id=bp_id,
            pool_type="managed_trial", limit=50, offset=0,
        )
        assert len(entries) == 7

        ev = await client.expire_credit_account(
            tenant=tenant, credit_account_id=acct.id, billing_period_id=bp_id,
            pool_type="managed_trial", idempotency_key="c3-exp", actor_user_id=actor_id,
        )
        assert ev.event_type == "expired_to_closed" and ev.expired_amount == 75

        events = await client.list_credit_lifecycle_events(
            tenant=tenant, credit_account_id=acct.id, billing_period_id=bp_id,
            pool_type="managed_trial", limit=50, offset=0,
        )
        assert len(events) == 2
    finally:
        await engine.dispose()
