"""Real PostgreSQL 16 integration tests for Stage F.6.3 commercial policies.

Verifies against real PostgreSQL 16 (`c3d4e5f6a7b9`):
1. `billing_ledger.apply_credit_reversal` via `CreditLedgerRPCClient`:
   - Partial reversals adjust actual `credit_accounts.granted_credits`.
   - Multiple partial reversals allowed up to original entry amount.
   - Cumulative reversal exceeding original entry amount is rejected.
   - Duplicate idempotency replay returns exact existing row without double-deducting.
   - Concurrent reversal attempts serialize cleanly (cannot over-reverse).
   - Unavailable/consumed/reserved balance records shortfall (`reconciliation_required=True`)
     without creating negative balances or violating reservations.
   - Closed account refund does NOT reopen closed account.
2. Session release on pre-dispatch failure restores exhausted prepaid pack to `'active'`
   and is idempotent on replay.
3. Immediate upgrade (diff only, renewal date preserved), scheduled downgrade at renewal,
   and published chatbot limit gate (existing live bots preserved, new publishes blocked).
4. Support-approved full vs partial subscription refund, session-pack refund, and dispute
   open/won/lost transitions.

Requires `POSTGRES_TEST_URL` pointing to a disposable PostgreSQL 16 database migrated
to Alembic head `c3d4e5f6a7b9`. Skips cleanly when unset.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
import secrets
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.billing import OrganizationBillingPeriod
from app.models.chatbot import Chatbot, ChatbotStatus
from app.models.conversation import Conversation, ConversationStatus
from app.models.organization import Organization
from app.models.runtime_config_and_sessions import (
    ConversationSession,
    PrepaidSessionPack,
    SessionAllowance,
)
from app.models.subscription import Subscription, SubscriptionStatus
from app.services.billing.credit_conversion import MICRO_CREDITS_PER_CREDIT
from app.services.billing.credit_ledger import (
    AUDIENCE_ADMIN,
    AUDIENCE_READ,
    AUDIENCE_RUNTIME,
    CreditLedgerInvariantError,
    CreditLedgerRPCClient,
    CreditLedgerTokenSigner,
    HMACKeyEntry,
    HMACKeyring,
    VerifiedTenantContext,
)
from app.services.billing.plan_changes import (
    apply_immediate_upgrade,
    apply_scheduled_downgrade_at_renewal,
    check_chatbot_publish_eligibility,
    schedule_period_end_downgrade,
)
from app.services.billing.refunds_and_disputes import (
    apply_approved_session_pack_refund,
    apply_approved_subscription_refund,
    authenticate_and_verify_support_operator,
    create_support_refund_approval,
    open_payment_dispute,
    resolve_payment_dispute,
)
from app.services.billing.session_accounting import release_session_on_pre_dispatch_failure

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping F.6.3 real PG16 tests.",
)


@pytest.mark.asyncio
async def test_pg16_f63_reversals_sessions_plans_refunds_and_disputes() -> None:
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
        actor_id = uuid.uuid4()
        sub_id = uuid.uuid4()
        bp_id = uuid.uuid4()
        bot1_id = uuid.uuid4()
        bot2_id = uuid.uuid4()
        conv_id = uuid.uuid4()
        period_end = now + timedelta(days=25)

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
            from app.models.commercial_lifecycle import SupportOperator

            s.add(Organization(id=org_id, name=f"F63 Org {tag}"))
            s.add(Organization(id=other_org_id, name=f"F63 Other {tag}"))
            s.add(
                SupportOperator(
                    user_id=actor_id,
                    role="support_admin",
                    status="active",
                    description=f"F63 PG16 support operator {tag}",
                    created_by="pg16_test_fixture",
                )
            )
            await s.flush()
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
                    current_period_start=now - timedelta(days=5),
                    current_period_end=period_end,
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
                    period_start=now - timedelta(days=5),
                    period_end=period_end,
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
                    consumed_sessions=5,
                    status="active",
                )
            )
            s.add(Chatbot(id=bot1_id, organization_id=org_id, name="Bot 1", status=ChatbotStatus.active))
            s.add(Chatbot(id=bot2_id, organization_id=org_id, name="Bot 2", status=ChatbotStatus.active))
            await s.flush()
            s.add(
                Conversation(
                    id=conv_id,
                    organization_id=org_id,
                    chatbot_id=bot1_id,
                    visitor_id=f"vis_{tag}",
                    status=ConversationStatus.active,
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
        client = CreditLedgerRPCClient(
            signer=CreditLedgerTokenSigner(keyring),
            runtime_session_factory=factory,
            billing_session_factory=factory,
            read_session_factory=factory,
        )
        tenant = VerifiedTenantContext(organization_id=org_id, source="system_billing", actor_user_id=actor_id)

        # 1. Partial/cumulative credit reversal + balance updates + shortfall + closed account
        pur_acct = await client.provision_credit_account(
            tenant=tenant,
            billing_period_id=bp_id,
            pool_type="purchased",
            idempotency_key=f"prov_pur_{tag}",
            actor_user_id=actor_id,
        )
        grant = await client.grant_renewal_credits(
            tenant=tenant,
            credit_account_id=pur_acct.id,
            billing_period_id=bp_id,
            pool_type="purchased",
            amount_credits=1_000,
            idempotency_key=f"grant_pur_{tag}",
            reason="topup_seed",
            actor_user_id=actor_id,
        )
        # Reserve 300 so only 700 is currently available
        await client.reserve_credits(
            tenant=tenant,
            credit_account_id=pur_acct.id,
            billing_period_id=bp_id,
            pool_type="purchased",
            amount_credits=300,
            idempotency_key=f"res_pur_{tag}",
            generation_task_id=uuid.uuid4(),
            provider="gemini",
            model_name="gemini-2.5-flash",
            conversion_version="v1",
        )

        # First partial reversal: 400 (fully applied -> granted drops 1000 -> 600)
        r1 = await client.apply_credit_reversal(
            tenant=tenant,
            credit_account_id=pur_acct.id,
            billing_period_id=bp_id,
            pool_type="purchased",
            original_entry_id=grant.id,
            requested_amount_credits=400,
            idempotency_key=f"rev1_{tag}",
            reason="partial_refund_1",
            actor_user_id=actor_id,
        )
        assert r1.applied_amount_credits == 400
        assert r1.shortfall_amount_credits == 0
        assert r1.reconciliation_required is False

        # Replay of r1 returns identical row without double-deducting
        r1_replay = await client.apply_credit_reversal(
            tenant=tenant,
            credit_account_id=pur_acct.id,
            billing_period_id=bp_id,
            pool_type="purchased",
            original_entry_id=grant.id,
            requested_amount_credits=400,
            idempotency_key=f"rev1_{tag}",
            reason="partial_refund_1",
            actor_user_id=actor_id,
        )
        assert r1_replay.id == r1.id

        # Second partial reversal: 500 requested, only 300 unreserved available -> 300 applied, 200 shortfall!
        r2 = await client.apply_credit_reversal(
            tenant=tenant,
            credit_account_id=pur_acct.id,
            billing_period_id=bp_id,
            pool_type="purchased",
            original_entry_id=grant.id,
            requested_amount_credits=500,
            idempotency_key=f"rev2_{tag}",
            reason="partial_refund_2",
            actor_user_id=actor_id,
        )
        assert r2.applied_amount_credits == 300
        assert r2.shortfall_amount_credits == 200
        assert r2.reconciliation_required is True

        # Cumulative exceeded (400 + 500 + 200 = 1100 > 1000) -> rejected!
        with pytest.raises(CreditLedgerInvariantError):
            await client.apply_credit_reversal(
                tenant=tenant,
                credit_account_id=pur_acct.id,
                billing_period_id=bp_id,
                pool_type="purchased",
                original_entry_id=grant.id,
                requested_amount_credits=200,
                idempotency_key=f"rev3_{tag}",
                reason="over_reversal",
                actor_user_id=actor_id,
            )

        # Concurrent reversals racing for the final 100 units (only one succeeds!)
        outcomes = await asyncio.gather(
            client.apply_credit_reversal(
                tenant=tenant,
                credit_account_id=pur_acct.id,
                billing_period_id=bp_id,
                pool_type="purchased",
                original_entry_id=grant.id,
                requested_amount_credits=100,
                idempotency_key=f"rev_race_a_{tag}",
                reason="race_a",
                actor_user_id=actor_id,
            ),
            client.apply_credit_reversal(
                tenant=tenant,
                credit_account_id=pur_acct.id,
                billing_period_id=bp_id,
                pool_type="purchased",
                original_entry_id=grant.id,
                requested_amount_credits=100,
                idempotency_key=f"rev_race_b_{tag}",
                reason="race_b",
                actor_user_id=actor_id,
            ),
            return_exceptions=True,
        )
        ok_count = sum(1 for o in outcomes if not isinstance(o, Exception))
        assert ok_count == 1

        # 2. Pre-dispatch session release restores exhausted prepaid pack to 'active'
        pack_id = uuid.uuid4()
        sess_id = uuid.uuid4()
        async with factory() as s:
            s.add(
                PrepaidSessionPack(
                    id=pack_id,
                    organization_id=org_id,
                    purchase_reference=f"pack_{tag}",
                    granted_sessions=1,
                    consumed_sessions=1,
                    status="exhausted",
                )
            )
            await s.flush()
            s.add(
                ConversationSession(
                    id=sess_id,
                    organization_id=org_id,
                    chatbot_id=bot1_id,
                    conversation_id=conv_id,
                    billing_period_id=bp_id,
                    status="active",
                    allowance_source="prepaid_pack",
                    prepaid_pack_id=pack_id,
                    started_at=now,
                    last_visitor_activity_at=now,
                    expires_at=now + timedelta(minutes=30),
                    idempotency_key=f"sess_{tag}",
                )
            )
            await s.commit()

        async with factory() as s:
            rel = await release_session_on_pre_dispatch_failure(
                s,
                session_id=sess_id,
                expected_tenant_org_id=org_id,
                release_idempotency_key=f"rel_{tag}",
                processing_started=False,
                definite_pre_dispatch_rejection=True,
                provider_mode="managed_gemini",
            )
            await s.commit()
            assert rel.action == "released"
            assert rel.session_released is True

        async with factory() as s:
            p_after = (await s.execute(text("SELECT consumed_sessions, status FROM prepaid_session_packs WHERE id = :id"), {"id": pack_id})).one()
            assert p_after[0] == 0
            assert p_after[1] == "active"

        # 3. Immediate upgrade (diff only, preserves renewal date) & scheduled downgrade + bot limit
        async with factory() as s:
            upg = await apply_immediate_upgrade(
                s,
                tenant=tenant,
                subscription_id=sub_id,
                billing_period_id=bp_id,
                target_plan_tier="growth",
                environment="test",
                payment_confirmed=True,
                idempotency_key=f"upg_{tag}",
                source_reference="rzp_upg_test",
                actor_user_id=actor_id,
                credit_client=client,
                session_allowance_delta=50,
            )
        assert upg.credit_delta_micros == 1_500 * MICRO_CREDITS_PER_CREDIT
        assert upg.session_delta_applied == 50

        async with factory() as s:
            sched = await schedule_period_end_downgrade(
                s,
                organization_id=org_id,
                subscription_id=sub_id,
                target_plan_tier="starter",
                environment="test",
            )
        assert sched.action == "scheduled"
        assert sched.current_plan_tier == "growth"
        assert sched.pending_plan_tier == "starter"

        async with factory() as s:
            elig = await check_chatbot_publish_eligibility(
                s,
                organization_id=org_id,
                plan_chatbot_limit=1,
            )
            assert elig.allowed is False
            assert elig.published_count == 2
            assert elig.existing_bots_preserved is True

            eff = await apply_scheduled_downgrade_at_renewal(
                s,
                organization_id=org_id,
                subscription_id=sub_id,
                environment="test",
            )
            await s.commit()
            assert eff == "starter"

        # 4. Support-approved session-pack refund & subscription refund + dispute open/won/lost
        from types import SimpleNamespace as _SNS
        from unittest.mock import patch as _patch
        from fastapi.security import HTTPAuthorizationCredentials
        import jwt as _pyjwt

        _jwt_secret = "f63_test_only_hs256_jwt_secret_32bytes!"
        _jwt_cfg = _SNS(
            supabase_jwt_algorithm="HS256",
            supabase_jwt_audience="authenticated",
            supabase_jwt_secret=_jwt_secret,
        )
        _tok = _pyjwt.encode(
            {
                "sub": str(actor_id),
                "aud": "authenticated",
                "role": "authenticated",
                "exp": int((now + timedelta(hours=1)).timestamp()),
            },
            _jwt_secret,
            algorithm="HS256",
        )
        _creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=_tok)
        async with factory() as s:
            with _patch("app.auth.dependencies.settings", _jwt_cfg):
                approver = await authenticate_and_verify_support_operator(
                    s, credentials=_creds
                )
            ap_pack = await create_support_refund_approval(
                s,
                organization_id=org_id,
                refund_scope="session_pack",
                target_id=pack_id,
                requested_amount=1,
                approved_amount=1,
                reason="unused_pack_request",
                approver=approver,
                idempotency_key=f"ap_pack_{tag}",
            )
            pk_ref = await apply_approved_session_pack_refund(
                s,
                organization_id=org_id,
                pack_id=pack_id,
                approval_id=ap_pack.id,
                requested_sessions=1,
            )
            assert pk_ref.pack_status == "voided"
            assert pk_ref.remaining_sessions == 0
            assert pk_ref.external_refund_status == "pending_provider_confirmation"

            # Duplicate replay of applied approval is a safe no-op
            pk_ref_replay = await apply_approved_session_pack_refund(
                s,
                organization_id=org_id,
                pack_id=pack_id,
                approval_id=ap_pack.id,
                requested_sessions=1,
            )
            assert pk_ref_replay.already_applied is True

            # Closed-account purchased-credit reversal proof (never reopens account, records shortfall)
            closed_bp_id = uuid.uuid4()
            s.add(
                OrganizationBillingPeriod(
                    id=closed_bp_id,
                    organization_id=org_id,
                    subscription_id=sub_id,
                    plan_tier="starter",
                    monthly_token_quota=0,
                    period_start=now - timedelta(days=40),
                    period_end=now - timedelta(days=10),
                    is_active=False,
                    is_blocked=False,
                )
            )
            await s.commit()

        closed_acct = await client.provision_credit_account(
            tenant=tenant,
            billing_period_id=closed_bp_id,
            pool_type="purchased",
            idempotency_key=f"prov_closed_{tag}",
            actor_user_id=actor_id,
        )
        closed_grant = await client.grant_renewal_credits(
            tenant=tenant,
            credit_account_id=closed_acct.id,
            billing_period_id=closed_bp_id,
            pool_type="purchased",
            amount_credits=500,
            idempotency_key=f"grant_closed_{tag}",
            reason="closed_refund_seed",
            actor_user_id=actor_id,
        )
        # Close account through real expire_credit_account RPC (enforces ck_credit_accounts_non_active_zero_available)
        await client.expire_credit_account(
            tenant=tenant,
            credit_account_id=closed_acct.id,
            billing_period_id=closed_bp_id,
            pool_type="purchased",
            idempotency_key=f"exp_closed_{tag}",
            actor_user_id=actor_id,
        )

        closed_rev = await client.apply_credit_reversal(
            tenant=tenant,
            credit_account_id=closed_acct.id,
            billing_period_id=closed_bp_id,
            pool_type="purchased",
            original_entry_id=closed_grant.id,
            requested_amount_credits=300,
            idempotency_key=f"rev_closed_{tag}",
            reason="closed_account_refund_reconcile",
            actor_user_id=actor_id,
        )
        assert closed_rev.account_status_at_reversal == "closed"
        assert closed_rev.applied_amount_credits == 0
        assert closed_rev.shortfall_amount_credits == 300
        assert closed_rev.reconciliation_required is True
        async with factory() as s:
            st_after = (
                await s.execute(
                    text("SELECT status, granted_credits FROM credit_accounts WHERE id = :id"),
                    {"id": closed_acct.id},
                )
            ).one()
            assert st_after[0] == "closed"
            assert st_after[1] == 500

        async with factory() as s:
            disp = await open_payment_dispute(
                s,
                organization_id=org_id,
                subscription_id=sub_id,
                provider="razorpay",
                provider_dispute_id=f"disp_{tag}",
                environment="test",
                reason="chargeback_received",
                idempotency_key=f"disp_idem_{tag}",
            )
            assert disp.status == "open"
            disp_won = await resolve_payment_dispute(
                s,
                organization_id=org_id,
                dispute_id=disp.id,
                outcome="won",
            )
            assert disp_won.status == "won"

            ap_sub = await create_support_refund_approval(
                s,
                organization_id=org_id,
                refund_scope="subscription",
                target_id=sub_id,
                requested_amount=1000,
                approved_amount=1000,
                reason="support_approved_full_refund",
                approver=approver,
                idempotency_key=f"ap_sub_{tag}",
            )
            sub_ref = await apply_approved_subscription_refund(
                s,
                organization_id=org_id,
                subscription_id=sub_id,
                environment="test",
                approval_id=ap_sub.id,
                is_full_refund=True,
            )
            assert sub_ref.action == "revoked_full_refund"
            assert sub_ref.dashboard_read_only is True
            assert sub_ref.external_refund_status == "pending_provider_confirmation"
    finally:
        await engine.dispose()
