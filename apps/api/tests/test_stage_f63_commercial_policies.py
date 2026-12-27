"""Offline tests for Stage F.6.3 commercial lifecycle policies.

Covers:
- Upgrade credit delta calculation (difference only, never full double-grant).
- Unconfirmed payment fails closed on upgrade.
- Session release strictly on definite pre-processing failure across Gemini, BYOK, Groq.
- Session kept consumed on processing started, partial output, or uncertain outcome.
- Refund approval required (no automatic refund approval).
- Purchased credit refund eligibility excludes consumed, expired, reserved, and closed accounts.
- Model registration and invariants for `BillingRefundApproval`, `CreditLedgerReversal`, `BillingDispute`.
- Dispute freeze blocks session balance usability (`usable_now=False`).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest

from app.db.base import Base
from app.models import register_all_models
from app.models.subscription import SubscriptionStatus
from app.services.billing.credit_conversion import MICRO_CREDITS_PER_CREDIT
from app.services.billing.credit_ledger.contract import (
    CreditAccountRecord,
    VerifiedTenantContext,
)
from app.services.billing.lifecycle_service import BillingLifecycleValidationError
from app.services.billing.plan_changes import (
    PlanChangePaymentRequiredError,
    apply_immediate_upgrade,
    compute_upgrade_credit_difference_micros,
)
from app.services.billing.refunds_and_disputes import (
    RefundAuthorizationError,
    RefundEligibilityError,
    RefundNotApprovedError,
    VerifiedSupportApproverContext,
    apply_approved_purchased_credit_refund,
    apply_approved_subscription_refund,
    create_support_refund_approval,
    evaluate_purchased_credit_refund_eligibility,
)
from app.services.billing.session_accounting import release_session_on_pre_dispatch_failure
from app.services.billing.session_packs import get_organization_session_balance


def _scalar_result(value: object) -> MagicMock:
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    res.scalar_one.return_value = value
    scalars = MagicMock()
    scalars.all.return_value = value if isinstance(value, list) else ([] if value is None else [value])
    res.scalars.return_value = scalars
    return res


def test_f63_models_registered_in_metadata() -> None:
    register_all_models()
    assert "billing_refund_approvals" in Base.metadata.tables
    assert "credit_ledger_reversals" in Base.metadata.tables
    assert "billing_disputes" in Base.metadata.tables


def test_upgrade_credit_difference_exact_delta_only() -> None:
    assert compute_upgrade_credit_difference_micros("starter", "growth") == 1_500 * MICRO_CREDITS_PER_CREDIT
    assert compute_upgrade_credit_difference_micros("growth", "agency") == 2_500 * MICRO_CREDITS_PER_CREDIT
    assert compute_upgrade_credit_difference_micros("starter", "agency") == 4_000 * MICRO_CREDITS_PER_CREDIT

    with pytest.raises(BillingLifecycleValidationError):
        compute_upgrade_credit_difference_micros("growth", "starter")
    with pytest.raises(BillingLifecycleValidationError):
        compute_upgrade_credit_difference_micros("starter", "starter")


@pytest.mark.asyncio
async def test_upgrade_fails_closed_without_confirmed_payment() -> None:
    org_id = uuid.uuid4()
    tenant = VerifiedTenantContext(organization_id=org_id, source="system_billing")
    with pytest.raises(PlanChangePaymentRequiredError):
        await apply_immediate_upgrade(
            AsyncMock(),
            tenant=tenant,
            subscription_id=uuid.uuid4(),
            billing_period_id=uuid.uuid4(),
            target_plan_tier="growth",
            environment="test",
            payment_confirmed=False,
            idempotency_key="upg_1",
            source_reference="ref_1",
            actor_user_id=uuid.uuid4(),
            credit_client=AsyncMock(),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_mode", ["managed_gemini", "byok", "groq"])
async def test_session_release_policy_across_all_providers(provider_mode: str) -> None:
    org_id = uuid.uuid4()
    session_id = uuid.uuid4()
    allowance_id = uuid.uuid4()

    # 1. Definite pre-dispatch failure -> released and counter decremented
    sess = SimpleNamespace(
        id=session_id,
        organization_id=org_id,
        status="active",
        allowance_source="included_monthly",
        session_allowance_id=allowance_id,
        prepaid_pack_id=None,
        released_at=None,
        release_reason=None,
        release_idempotency_key=None,
    )
    allowance = SimpleNamespace(id=allowance_id, consumed_sessions=3, granted_sessions=10)
    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(None),
            _scalar_result(sess),
            _scalar_result(allowance),
        ]
    )
    res = await release_session_on_pre_dispatch_failure(
        db,
        session_id=session_id,
        expected_tenant_org_id=org_id,
        release_idempotency_key=f"rel_{provider_mode}",
        processing_started=False,
        definite_pre_dispatch_rejection=True,
        provider_mode=provider_mode,
    )
    assert res.action == "released"
    assert res.session_released is True
    assert allowance.consumed_sessions == 2
    assert sess.status == "released"

    # 2. Processing started -> kept consumed
    sess2 = SimpleNamespace(
        id=session_id,
        organization_id=org_id,
        status="active",
        allowance_source="included_monthly",
        session_allowance_id=allowance_id,
        prepaid_pack_id=None,
        release_reason=None,
    )
    db2 = AsyncMock()
    db2.execute = AsyncMock(side_effect=[_scalar_result(None), _scalar_result(sess2)])
    res2 = await release_session_on_pre_dispatch_failure(
        db2,
        session_id=session_id,
        expected_tenant_org_id=org_id,
        release_idempotency_key=f"rel2_{provider_mode}",
        processing_started=True,
        definite_pre_dispatch_rejection=False,
        provider_mode=provider_mode,
    )
    assert res2.action == "kept_consumed"
    assert res2.session_released is False

    # 3. Partial output delivered -> kept consumed
    db3 = AsyncMock()
    db3.execute = AsyncMock(side_effect=[_scalar_result(None), _scalar_result(sess2)])
    res3 = await release_session_on_pre_dispatch_failure(
        db3,
        session_id=session_id,
        expected_tenant_org_id=org_id,
        release_idempotency_key=f"rel3_{provider_mode}",
        processing_started=False,
        definite_pre_dispatch_rejection=True,
        partial_output_delivered=True,
        provider_mode=provider_mode,
    )
    assert res3.action == "kept_consumed"
    assert "partial_output_delivered" in res3.reason

    # 4. Uncertain outcome -> kept consumed
    db4 = AsyncMock()
    db4.execute = AsyncMock(side_effect=[_scalar_result(None), _scalar_result(sess2)])
    res4 = await release_session_on_pre_dispatch_failure(
        db4,
        session_id=session_id,
        expected_tenant_org_id=org_id,
        release_idempotency_key=f"rel4_{provider_mode}",
        processing_started=False,
        definite_pre_dispatch_rejection=False,
        provider_mode=provider_mode,
    )
    assert res4.action == "kept_consumed"
    assert "uncertain_outcome" in res4.reason


def test_purchased_credit_refund_eligibility_rules() -> None:
    now = datetime.now(timezone.utc)
    acct = CreditAccountRecord(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        billing_period_id=uuid.uuid4(),
        pool_type="purchased",
        status="active",
        granted_credits=1000,
        consumed_credits=200,
        reserved_credits=150,
        expired_credits=50,
        absorbed_overrun_credits=0,
        created_at=now,
        updated_at=now,
    )
    elig = evaluate_purchased_credit_refund_eligibility(acct)
    assert elig.eligible_micro_credits == 600
    assert elig.blocked_by_reservation_micro_credits == 150
    assert elig.non_refundable_consumed_micro_credits == 200
    assert elig.non_refundable_expired_micro_credits == 50

    # Closed account WITH genuinely unused/unexpired balance reports eligible WITHOUT reopening
    closed_unexpired = evaluate_purchased_credit_refund_eligibility(
        acct.model_copy(update={"status": "closed"})
    )
    assert closed_unexpired.eligible_micro_credits == 600
    assert closed_unexpired.requires_reconciliation_without_reopen is True

    # Closed account where remaining balance was expired under 10-day policy -> 0 eligible
    closed_expired = evaluate_purchased_credit_refund_eligibility(
        acct.model_copy(
            update={
                "status": "closed",
                "granted_credits": 1000,
                "consumed_credits": 200,
                "reserved_credits": 0,
                "expired_credits": 800,
            }
        )
    )
    assert closed_expired.eligible_micro_credits == 0
    assert closed_expired.requires_reconciliation_without_reopen is False

    with pytest.raises(RefundEligibilityError):
        evaluate_purchased_credit_refund_eligibility(acct.model_copy(update={"pool_type": "included"}))


@pytest.mark.asyncio
async def test_support_approver_authorization_and_recovery_semantics() -> None:
    # Ordinary org member role or raw UUID rejected
    with pytest.raises(RefundAuthorizationError):
        VerifiedSupportApproverContext(user_id=uuid.uuid4(), role="member")  # type: ignore[arg-type]

    with pytest.raises(RefundAuthorizationError):
        await create_support_refund_approval(
            AsyncMock(),
            organization_id=uuid.uuid4(),
            refund_scope="purchased_credits",
            target_id=uuid.uuid4(),
            requested_amount=100,
            approved_amount=100,
            reason="genuine_reason",
            approver=uuid.uuid4(),  # type: ignore[arg-type]
            idempotency_key="ap_bad",
        )

    # Failed ledger RPC leaves approval in 'approved' state (never prematurely marked 'applied')
    org_id = uuid.uuid4()
    acct_id = uuid.uuid4()
    ap_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    approval = SimpleNamespace(
        id=ap_id,
        organization_id=org_id,
        refund_scope="purchased_credits",
        target_id=acct_id,
        requested_amount=500,
        approved_amount=500,
        reason="support_verified",
        status="approved",
    )
    acct = CreditAccountRecord(
        id=acct_id,
        organization_id=org_id,
        billing_period_id=uuid.uuid4(),
        pool_type="purchased",
        status="active",
        granted_credits=1000,
        consumed_credits=0,
        reserved_credits=0,
        expired_credits=0,
        absorbed_overrun_credits=0,
        created_at=now,
        updated_at=now,
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_scalar_result(approval))
    failing_client = AsyncMock()
    failing_client.apply_credit_reversal = AsyncMock(side_effect=RuntimeError("rpc_timeout"))

    with pytest.raises(RuntimeError, match="rpc_timeout"):
        await apply_approved_purchased_credit_refund(
            db,
            tenant=VerifiedTenantContext(organization_id=org_id, source="system_billing"),
            credit_client=failing_client,
            credit_account_id=acct_id,
            billing_period_id=acct.billing_period_id,
            original_entry_id=uuid.uuid4(),
            approval_id=ap_id,
            requested_refund_micros=500,
            idempotency_key="rev_retry_1",
            actor_user_id=uuid.uuid4(),
            account_snapshot=acct,
        )
    assert approval.status == "approved"


@pytest.mark.asyncio
async def test_unapproved_subscription_refund_rejected() -> None:
    with pytest.raises(RefundNotApprovedError):
        await apply_approved_subscription_refund(
            AsyncMock(),
            organization_id=uuid.uuid4(),
            subscription_id=uuid.uuid4(),
            environment="test",
            approval_id=None,
            is_full_refund=True,
        )


@pytest.mark.asyncio
async def test_dispute_frozen_subscription_blocks_session_usability() -> None:
    org_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    sub = SimpleNamespace(
        status=SubscriptionStatus.active,
        current_period_end=now + timedelta(days=10),
        past_due_since=None,
        dispute_frozen=True,
    )
    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result([sub]),
            _scalar_result(None),
            _scalar_result([]),
        ]
    )
    bal = await get_organization_session_balance(
        db,
        organization_id=org_id,
        environment="test",
        now=now,
    )
    assert bal.usable_now is False


@pytest.mark.asyncio
async def test_credit_coordinator_blocks_dispute_frozen_reservation() -> None:
    from app.services.billing.credit_conversion import CreditRateSchedule
    from app.services.billing.credit_coordinator import CreditCoordinator, CreditCoordinatorError

    coord = CreditCoordinator(client=AsyncMock())
    sched = CreditRateSchedule(
        model_name="gemini-2.5-flash",
        pricing_version="v1",
        conversion_version="v1",
        input_rate_micros_per_million=300_000,
        cached_input_rate_micros_per_million=75_000,
        output_rate_micros_per_million=2_500_000,
        is_active=True,
    )
    # Missing db context fails closed (cannot bypass dispute checks)
    with pytest.raises(CreditCoordinatorError, match="database session"):
        await coord.reserve_for_turn(
            tenant=VerifiedTenantContext(organization_id=uuid.uuid4(), source="system_billing"),
            billing_period_id=uuid.uuid4(),
            generation_task_id=uuid.uuid4(),
            attempt_number=1,
            provider="gemini",
            model_name="gemini-2.5-flash",
            schedule=sched,
            reservation_micro_credits=1000,
            db=None,
        )

    # Authoritative DB dispute check blocks reservation
    dispute_db = AsyncMock()
    dispute_db.execute = AsyncMock(return_value=_scalar_result(uuid.uuid4()))
    with pytest.raises(CreditCoordinatorError, match="dispute"):
        await coord.reserve_for_turn(
            tenant=VerifiedTenantContext(organization_id=uuid.uuid4(), source="system_billing"),
            billing_period_id=uuid.uuid4(),
            generation_task_id=uuid.uuid4(),
            attempt_number=1,
            provider="gemini",
            model_name="gemini-2.5-flash",
            schedule=sched,
            reservation_micro_credits=1000,
            db=dispute_db,
        )
