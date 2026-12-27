"""Real PostgreSQL 16 verification for Stage F.6.6 trusted support operations.

Verifies against real PG16 (`e5f6a7b8c9d1`):
- `support_operators` authentication rejects unknown, nil, revoked, ordinary org
  members, and `system_billing_principals` worker principals.
- Authorized human support operator creates refund approval with atomic append-only
  `support_billing_audit_logs` record (`decision='awaiting_external_execution'`).
- Duplicate idempotency key returns existing approval cleanly without duplicate audit rows.
- Cross-tenant dispute resolution is denied.
- Authorized dispute resolution writes append-only audit record and clears/applies freeze.
- `support_billing_audit_logs` rejects `UPDATE` and `DELETE` via DB immutability trigger.
- Least-privilege matrix: `anon`, `authenticated`, `aptlyst_app` have ZERO privileges;
  `aptlyst_billing` has `SELECT`-only on `support_operators` and `SELECT, INSERT` only
  on `support_billing_audit_logs`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.commercial_lifecycle import SupportOperator
from app.models.organization import MemberRole, Organization, OrganizationMember
from app.models.subscription import Subscription, SubscriptionStatus
from app.models.system_principal import SystemBillingPrincipal
from app.services.billing.lifecycle_service import BillingLifecycleTenantError
from app.services.billing.refunds_and_disputes import (
    RefundAuthorizationError,
    apply_approved_subscription_refund,
    create_support_refund_approval_verified,
    open_payment_dispute,
    resolve_payment_dispute_by_support,
    verify_support_operator,
)

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping Stage F.6.6 real PG16 tests.",
)


@pytest.mark.asyncio
async def test_pg16_f66_support_operator_auth_approval_dispute_and_append_only_audit() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid.uuid4().hex[:8]
    now = datetime.now(timezone.utc)

    org_a, org_b = uuid.uuid4(), uuid.uuid4()
    sub_a = uuid.uuid4()
    support_id = uuid.uuid4()
    revoked_id = uuid.uuid4()
    worker_principal_id = uuid.uuid4()
    member_id = uuid.uuid4()
    unknown_id = uuid.uuid4()

    try:
        async with factory() as s:
            s.add_all(
                [
                    Organization(id=org_a, name=f"F66 Org A {tag}"),
                    Organization(id=org_b, name=f"F66 Org B {tag}"),
                    SupportOperator(
                        user_id=support_id,
                        role="support_admin",
                        status="active",
                        description=f"F66 active support {tag}",
                        created_by="pg16_test_fixture",
                    ),
                    SupportOperator(
                        user_id=revoked_id,
                        role="billing_operator",
                        status="revoked",
                        description=f"F66 revoked support {tag}",
                        created_by="pg16_test_fixture",
                        revoked_at=now,
                        revoked_by="pg16_test_fixture",
                        revocation_reason="offboarded",
                    ),
                    SystemBillingPrincipal(
                        id=worker_principal_id,
                        principal_type="razorpay_test_bridge_worker",
                        designated_role="razorpay_test_bridge_worker",
                        environment="test",
                        status="active",
                        description=f"F66 worker principal {tag}",
                        created_by="pg16_test_fixture",
                    ),
                ]
            )
            await s.flush()
            s.add(
                OrganizationMember(
                    organization_id=org_a,
                    user_id=member_id,
                    role=MemberRole.owner,
                )
            )
            s.add(
                Subscription(
                    id=sub_a,
                    organization_id=org_a,
                    provider="razorpay",
                    provider_customer_id=f"cust_f66_{tag}",
                    provider_subscription_id=f"sub_f66_{tag}",
                    provider_plan_id="plan_test_starter",
                    merchant_account_id=f"acc_f66_{tag}",
                    environment="test",
                    plan_tier="starter",
                    status=SubscriptionStatus.active,
                    current_period_start=now - timedelta(days=1),
                    current_period_end=now + timedelta(days=29),
                )
            )
            await s.commit()

        # 1. Negative auth cases
        async with factory() as s:
            for bad_id in (uuid.UUID(int=0), unknown_id, revoked_id, worker_principal_id, member_id):
                with pytest.raises(RefundAuthorizationError):
                    await verify_support_operator(s, bad_id)

        # 2. Authorized support operator creates refund approval + immutable audit log
        async with factory() as s:
            approval = await create_support_refund_approval_verified(
                s,
                organization_id=org_a,
                refund_scope="subscription",
                target_id=sub_a,
                requested_amount=9900,
                approved_amount=9900,
                reason="verified duplicate charge",
                actor_user_id=support_id,
                idempotency_key=f"f66_ref_{tag}",
            )
            assert approval.status == "approved"
            assert approval.approved_by_user_id == support_id

            # Duplicate approval idempotent replay
            replay = await create_support_refund_approval_verified(
                s,
                organization_id=org_a,
                refund_scope="subscription",
                target_id=sub_a,
                requested_amount=9900,
                approved_amount=9900,
                reason="verified duplicate charge",
                actor_user_id=support_id,
                idempotency_key=f"f66_ref_{tag}",
            )
            assert replay.id == approval.id

        # 3. Execute internal subscription refund (full -> pending_provider_confirmation)
        async with factory() as s:
            res = await apply_approved_subscription_refund(
                s,
                organization_id=org_a,
                subscription_id=sub_a,
                environment="test",
                approval_id=approval.id,
                is_full_refund=True,
            )
            assert res.action == "revoked_full_refund"
            assert res.external_refund_status == "pending_provider_confirmation"
            assert res.dashboard_read_only is True

        # 4. Dispute open -> cross-tenant denied -> authorized support resolution
        async with factory() as s:
            dispute = await open_payment_dispute(
                s,
                organization_id=org_a,
                subscription_id=sub_a,
                provider="razorpay",
                provider_dispute_id=f"disp_f66_{tag}",
                environment="test",
                reason="fraud_review",
                idempotency_key=f"f66_disp_{tag}",
            )
            with pytest.raises(BillingLifecycleTenantError):
                await resolve_payment_dispute_by_support(
                    s,
                    organization_id=org_b,
                    dispute_id=dispute.id,
                    outcome="won",
                    actor_user_id=support_id,
                    reason="cross tenant attempt",
                    idempotency_key=f"f66_dres_bad_{tag}",
                )
            resolved = await resolve_payment_dispute_by_support(
                s,
                organization_id=org_a,
                dispute_id=dispute.id,
                outcome="won",
                actor_user_id=support_id,
                reason="evidence accepted",
                idempotency_key=f"f66_dres_ok_{tag}",
            )
            assert resolved.status == "won"

        # 5. Append-only immutability trigger blocks UPDATE and DELETE
        async with factory() as s:
            audit_rows = (
                await s.execute(
                    text(
                        "SELECT id, decision FROM support_billing_audit_logs "
                        "WHERE organization_id = :org ORDER BY created_at"
                    ),
                    {"org": org_a},
                )
            ).all()
            assert len(audit_rows) == 2
            assert audit_rows[0][1] == "awaiting_external_execution"
            assert audit_rows[1][1] == "completed"
            audit_id = audit_rows[0][0]

            with pytest.raises(DBAPIError, match="append-only"):
                await s.execute(
                    text("UPDATE support_billing_audit_logs SET reason = 'tampered' WHERE id = :id"),
                    {"id": audit_id},
                )
            await s.rollback()

            with pytest.raises(DBAPIError, match="append-only"):
                await s.execute(
                    text("DELETE FROM support_billing_audit_logs WHERE id = :id"),
                    {"id": audit_id},
                )
            await s.rollback()

        # 6. Least-privilege matrix check
        async with factory() as s:
            for denied_role in ("anon", "authenticated", "aptlyst_app"):
                exists = (
                    await s.execute(
                        text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :r)"),
                        {"r": denied_role},
                    )
                ).scalar_one()
                if exists:
                    for tbl in ("support_operators", "support_billing_audit_logs"):
                        for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                            has_priv = (
                                await s.execute(
                                    text("SELECT has_table_privilege(:r, :t, :p)"),
                                    {"r": denied_role, "t": f"public.{tbl}", "p": priv},
                                )
                            ).scalar_one()
                            assert has_priv is False, f"{denied_role} must not have {priv} on {tbl}"

            billing_exists = (
                await s.execute(
                    text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aptlyst_billing')")
                )
            ).scalar_one()
            if billing_exists:
                assert (
                    await s.execute(
                        text("SELECT has_table_privilege('aptlyst_billing', 'public.support_operators', 'SELECT')")
                    )
                ).scalar_one() is True
                for priv in ("INSERT", "UPDATE", "DELETE"):
                    assert (
                        await s.execute(
                            text("SELECT has_table_privilege('aptlyst_billing', 'public.support_operators', :p)"),
                            {"p": priv},
                        )
                    ).scalar_one() is False
                for priv in ("SELECT", "INSERT"):
                    assert (
                        await s.execute(
                            text("SELECT has_table_privilege('aptlyst_billing', 'public.support_billing_audit_logs', :p)"),
                            {"p": priv},
                        )
                    ).scalar_one() is True
                for priv in ("UPDATE", "DELETE"):
                    assert (
                        await s.execute(
                            text("SELECT has_table_privilege('aptlyst_billing', 'public.support_billing_audit_logs', :p)"),
                            {"p": priv},
                        )
                    ).scalar_one() is False
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pg16_f661_legacy_create_support_refund_approval_cannot_bypass_persisted_auth() -> None:
    """Stage F.6.6.1 regression: caller-constructed VerifiedSupportApproverContext
    cannot bypass persisted support_operators verification via create_support_refund_approval().
    """
    from app.services.billing.refunds_and_disputes import (
        VerifiedSupportApproverContext,
        create_support_refund_approval,
    )

    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid.uuid4().hex[:8]
    now = datetime.now(timezone.utc)

    org_id, sub_id = uuid.uuid4(), uuid.uuid4()
    billing_op_id = uuid.uuid4()
    revoked_id = uuid.uuid4()
    worker_id = uuid.uuid4()
    member_id = uuid.uuid4()
    unregistered_id = uuid.uuid4()

    try:
        async with factory() as s:
            s.add_all(
                [
                    Organization(id=org_id, name=f"F661 Org {tag}"),
                    SupportOperator(
                        user_id=billing_op_id,
                        role="billing_operator",
                        status="active",
                        description=f"F661 billing op {tag}",
                        created_by="pg16_test_fixture",
                    ),
                    SupportOperator(
                        user_id=revoked_id,
                        role="support_admin",
                        status="revoked",
                        description=f"F661 revoked {tag}",
                        created_by="pg16_test_fixture",
                        revoked_at=now,
                        revoked_by="pg16_test_fixture",
                        revocation_reason="revoked_test",
                    ),
                    SystemBillingPrincipal(
                        id=worker_id,
                        principal_type="razorpay_test_bridge_worker",
                        designated_role="razorpay_test_bridge_worker",
                        environment="test",
                        status="active",
                        description=f"F661 worker {tag}",
                        created_by="pg16_test_fixture",
                    ),
                ]
            )
            await s.flush()
            s.add(
                OrganizationMember(
                    organization_id=org_id,
                    user_id=member_id,
                    role=MemberRole.owner,
                )
            )
            s.add(
                Subscription(
                    id=sub_id,
                    organization_id=org_id,
                    provider="razorpay",
                    provider_customer_id=f"cust_f661_{tag}",
                    provider_subscription_id=f"sub_f661_{tag}",
                    provider_plan_id="plan_test_starter",
                    merchant_account_id=f"acc_f661_{tag}",
                    environment="test",
                    plan_tier="starter",
                    status=SubscriptionStatus.active,
                    current_period_start=now - timedelta(days=1),
                    current_period_end=now + timedelta(days=29),
                )
            )
            await s.commit()

        # Forged/unregistered, revoked, worker principal, org member, and role-escalated contexts
        # MUST all fail closed with ZERO approvals or audit rows written.
        forged_cases = [
            ("unregistered", VerifiedSupportApproverContext(user_id=unregistered_id, role="support_admin")),
            ("revoked", VerifiedSupportApproverContext(user_id=revoked_id, role="support_admin")),
            ("worker", VerifiedSupportApproverContext(user_id=worker_id, role="support_admin")),
            ("org_member", VerifiedSupportApproverContext(user_id=member_id, role="support_admin")),
            ("role_escalation", VerifiedSupportApproverContext(user_id=billing_op_id, role="support_admin")),
        ]
        async with factory() as s:
            for label, forged in forged_cases:
                with pytest.raises(RefundAuthorizationError):
                    await create_support_refund_approval(
                        s,
                        organization_id=org_id,
                        refund_scope="subscription",
                        target_id=sub_id,
                        requested_amount=9900,
                        approved_amount=9900,
                        reason=f"forged_{label}",
                        approver=forged,
                        idempotency_key=f"f661_forged_{label}_{tag}",
                    )
            assert (
                await s.execute(
                    text("SELECT count(*) FROM billing_refund_approvals WHERE organization_id = :org"),
                    {"org": org_id},
                )
            ).scalar_one() == 0
            assert (
                await s.execute(
                    text("SELECT count(*) FROM support_billing_audit_logs WHERE organization_id = :org"),
                    {"org": org_id},
                )
            ).scalar_one() == 0

            # Genuine persisted billing_operator claiming its actual role succeeds + writes audit log.
            valid_ctx = VerifiedSupportApproverContext(user_id=billing_op_id, role="billing_operator")
            approval = await create_support_refund_approval(
                s,
                organization_id=org_id,
                refund_scope="subscription",
                target_id=sub_id,
                requested_amount=9900,
                approved_amount=9900,
                reason="legitimate_operator_approval",
                approver=valid_ctx,
                idempotency_key=f"f661_valid_{tag}",
            )
            assert approval.approved_by_user_id == billing_op_id
            assert (
                await s.execute(
                    text("SELECT count(*) FROM billing_refund_approvals WHERE organization_id = :org"),
                    {"org": org_id},
                )
            ).scalar_one() == 1
            assert (
                await s.execute(
                    text("SELECT count(*) FROM support_billing_audit_logs WHERE organization_id = :org"),
                    {"org": org_id},
                )
            ).scalar_one() == 1
    finally:
        await engine.dispose()
