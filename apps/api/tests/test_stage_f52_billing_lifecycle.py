"""Offline tests for Stage F.5.2 payment-independent billing lifecycle foundation."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

from pydantic import ValidationError
import pytest

from app.services.billing.credit_conversion import MICRO_CREDITS_PER_CREDIT
from app.services.billing.credit_ledger.contract import (
    CreditAccountRecord,
    CreditLedgerEntryRecord,
    CreditLifecycleEventRecord,
    VerifiedTenantContext,
)
from app.services.billing.lifecycle_service import (
    BillingLifecycleTenantError,
    BillingLifecycleValidationError,
    InternalBillingEvent,
    InternalBillingEventType,
    get_approved_included_micro_credits,
    process_internal_billing_event,
)


def _acct(org_id: uuid.UUID, period_id: uuid.UUID, status: str = "active") -> CreditAccountRecord:
    ts = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)
    return CreditAccountRecord(
        id=uuid.uuid4(),
        organization_id=org_id,
        billing_period_id=period_id,
        pool_type="included",
        status=status,
        granted_credits=0,
        consumed_credits=0,
        reserved_credits=0,
        expired_credits=0,
        absorbed_overrun_credits=0,
        created_at=ts,
        updated_at=ts,
    )


def _entry(acct: CreditAccountRecord, amount: int, idem_key: str) -> CreditLedgerEntryRecord:
    return CreditLedgerEntryRecord(
        id=uuid.uuid4(),
        organization_id=acct.organization_id,
        credit_account_id=acct.id,
        billing_period_id=acct.billing_period_id,
        pool_type="included",
        entry_type="renewal_grant",
        amount_credits=amount,
        idempotency_key=idem_key,
        created_at=datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc),
    )


def _lifecycle_ev(acct: CreditAccountRecord, idem_key: str) -> CreditLifecycleEventRecord:
    return CreditLifecycleEventRecord(
        id=uuid.uuid4(),
        organization_id=acct.organization_id,
        credit_account_id=acct.id,
        billing_period_id=acct.billing_period_id,
        pool_type="included",
        event_type="expired_to_closed",
        new_status="closed",
        expired_amount=0,
        idempotency_key=idem_key,
        context_fingerprint="a" * 64,
        auth_key_id="k1",
        actor_role="aptlyst_billing",
        created_at=datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc),
    )


def _fake_db(*, sub=None, period=None, existing_allowance=None):
    db = MagicMock()
    results = []
    for obj in (sub, period, existing_allowance):
        r = MagicMock()
        r.scalar_one_or_none.return_value = obj
        results.append(r)
    db.execute = AsyncMock(side_effect=results)
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.refresh = AsyncMock()
    return db


def _event(
    *,
    org_id: uuid.UUID,
    sub_id: uuid.UUID,
    period_id: uuid.UUID,
    event_type: InternalBillingEventType = InternalBillingEventType.SUBSCRIPTION_ACTIVATED,
    prev_period_id: uuid.UUID | None = None,
    plan_tier: str = "starter",
    env: str = "test",
    idem_key: str = "evt-key-1",
    sessions: int | None = None,
) -> InternalBillingEvent:
    return InternalBillingEvent(
        event_id=uuid.uuid4(),
        event_type=event_type,
        organization_id=org_id,
        subscription_id=sub_id,
        billing_period_id=period_id,
        previous_billing_period_id=prev_period_id,
        plan_tier=plan_tier,  # type: ignore[arg-type]
        environment=env,  # type: ignore[arg-type]
        effective_at=datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc),
        idempotency_key=idem_key,
        source_reference="src-ref-1",
        actor_user_id=uuid.uuid4(),
        approved_monthly_sessions=sessions,
    )


def test_approved_plan_credit_grants() -> None:
    assert get_approved_included_micro_credits("starter") == 1_000 * MICRO_CREDITS_PER_CREDIT
    assert get_approved_included_micro_credits("growth") == 2_500 * MICRO_CREDITS_PER_CREDIT
    assert get_approved_included_micro_credits("agency") == 5_000 * MICRO_CREDITS_PER_CREDIT
    with pytest.raises(BillingLifecycleValidationError):
        get_approved_included_micro_credits("free")


def test_internal_billing_event_validation_rejects_bad_inputs() -> None:
    base = dict(
        event_id=uuid.uuid4(),
        event_type=InternalBillingEventType.SUBSCRIPTION_ACTIVATED,
        organization_id=uuid.uuid4(),
        subscription_id=uuid.uuid4(),
        billing_period_id=uuid.uuid4(),
        plan_tier="starter",
        environment="test",
        effective_at=datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc),
        idempotency_key="k1",
        source_reference="s1",
        actor_user_id=uuid.uuid4(),
    )
    # Naive datetime rejected
    with pytest.raises(ValidationError):
        InternalBillingEvent(**{**base, "effective_at": datetime(2026, 12, 26, 0, 0, 0)})
    # Boolean sessions rejected
    with pytest.raises(ValidationError):
        InternalBillingEvent(**{**base, "approved_monthly_sessions": True})
    # Blank idempotency key rejected
    with pytest.raises(ValidationError):
        InternalBillingEvent(**{**base, "idempotency_key": "   "})
    # Unknown plan rejected
    with pytest.raises(ValidationError):
        InternalBillingEvent(**{**base, "plan_tier": "enterprise"})


@pytest.mark.asyncio
async def test_activation_grants_exact_credits_and_skips_sessions_when_unspecified() -> None:
    org_id, sub_id, bp_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    tenant = VerifiedTenantContext(organization_id=org_id, source="system_billing")
    sub = SimpleNamespace(id=sub_id, organization_id=org_id, environment="test", plan_tier="growth")
    period = SimpleNamespace(id=bp_id, organization_id=org_id, subscription_id=sub_id)
    new_acct = _acct(org_id, bp_id)

    client = MagicMock()
    client.provision_credit_account = AsyncMock(return_value=new_acct)
    client.grant_renewal_credits = AsyncMock(
        side_effect=lambda **kw: _entry(new_acct, kw["amount_credits"], kw["idempotency_key"])
    )
    db = _fake_db(sub=sub, period=period)

    res = await process_internal_billing_event(
        db,
        event=_event(org_id=org_id, sub_id=sub_id, period_id=bp_id, plan_tier="growth", sessions=None),
        tenant=tenant,
        credit_client=client,
    )
    assert res.status == "applied"
    assert res.credits_granted_micros == 2_500 * MICRO_CREDITS_PER_CREDIT
    assert res.session_allowance is None
    assert res.session_allowance_created is False
    assert db.add.call_count == 0
    assert client.provision_credit_account.await_count == 1
    assert client.grant_renewal_credits.await_count == 1


@pytest.mark.asyncio
async def test_renewal_expires_previous_included_account_and_provisions_sessions_idempotently() -> None:
    org_id, sub_id = uuid.uuid4(), uuid.uuid4()
    old_bp, new_bp = uuid.uuid4(), uuid.uuid4()
    tenant = VerifiedTenantContext(organization_id=org_id, source="system_billing")
    sub = SimpleNamespace(id=sub_id, organization_id=org_id, environment="test", plan_tier="agency")
    period = SimpleNamespace(id=new_bp, organization_id=org_id, subscription_id=sub_id)
    old_acct = _acct(org_id, old_bp, status="active")
    new_acct = _acct(org_id, new_bp, status="active")

    client = MagicMock()
    client.list_credit_accounts = AsyncMock(return_value=[old_acct])
    client.expire_credit_account = AsyncMock(
        side_effect=lambda **kw: _lifecycle_ev(old_acct, kw["idempotency_key"])
    )
    client.provision_credit_account = AsyncMock(return_value=new_acct)
    client.grant_renewal_credits = AsyncMock(
        side_effect=lambda **kw: _entry(new_acct, kw["amount_credits"], kw["idempotency_key"])
    )
    db = _fake_db(sub=sub, period=period, existing_allowance=None)

    ev = _event(
        org_id=org_id,
        sub_id=sub_id,
        period_id=new_bp,
        prev_period_id=old_bp,
        event_type=InternalBillingEventType.SUBSCRIPTION_RENEWED,
        plan_tier="agency",
        sessions=500,
    )
    res = await process_internal_billing_event(db, event=ev, tenant=tenant, credit_client=client)
    assert res.status == "applied"
    assert res.credits_granted_micros == 5_000 * MICRO_CREDITS_PER_CREDIT
    assert len(res.expired_previous_events) == 1
    assert client.expire_credit_account.await_count == 1
    assert res.session_allowance_created is True
    assert db.add.call_count == 1


@pytest.mark.asyncio
async def test_cross_tenant_env_mismatch_and_excluded_events_fail_closed() -> None:
    org_id, other_org, sub_id, bp_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    client = MagicMock()
    client.provision_credit_account = AsyncMock()
    db = _fake_db()

    # Cross-tenant mismatch
    with pytest.raises(BillingLifecycleTenantError):
        await process_internal_billing_event(
            db,
            event=_event(org_id=other_org, sub_id=sub_id, period_id=bp_id),
            tenant=VerifiedTenantContext(organization_id=org_id, source="system_billing"),
            credit_client=client,
        )
    assert client.provision_credit_account.await_count == 0

    # Excluded event type does not touch ledger or DB
    res_excl = await process_internal_billing_event(
        db,
        event=_event(
            org_id=org_id,
            sub_id=sub_id,
            period_id=bp_id,
            event_type=InternalBillingEventType.PAYMENT_SUCCEEDED,
        ),
        tenant=VerifiedTenantContext(organization_id=org_id, source="system_billing"),
        credit_client=client,
    )
    assert res_excl.status == "unsupported_excluded"
    assert client.provision_credit_account.await_count == 0

    # Environment mismatch fails closed
    sub_live = SimpleNamespace(id=sub_id, organization_id=org_id, environment="live", plan_tier="starter")
    db2 = _fake_db(sub=sub_live)
    with pytest.raises(BillingLifecycleTenantError):
        await process_internal_billing_event(
            db2,
            event=_event(org_id=org_id, sub_id=sub_id, period_id=bp_id, env="test"),
            tenant=VerifiedTenantContext(organization_id=org_id, source="system_billing"),
            credit_client=client,
        )
    assert client.provision_credit_account.await_count == 0


@pytest.mark.asyncio
async def test_partial_failure_recovery_resumes_safely_with_deterministic_keys() -> None:
    """Covers:
    1. Previous account expires (including to 'closing' with outstanding reservations), then provisioning fails.
    2. Retry skips already-closing previous account and completes provision -> grant -> session allowance.
    3. Provisioning succeeds, grant fails -> retry uses identical deterministic keys.
    4. Grant succeeds, session allowance commit fails -> retry finishes allowance without duplicating grants.
    """
    org_id, sub_id = uuid.uuid4(), uuid.uuid4()
    old_bp, new_bp = uuid.uuid4(), uuid.uuid4()
    tenant = VerifiedTenantContext(organization_id=org_id, source="system_billing")
    sub = SimpleNamespace(id=sub_id, organization_id=org_id, environment="test", plan_tier="starter")
    period = SimpleNamespace(id=new_bp, organization_id=org_id, subscription_id=sub_id)
    old_active = _acct(org_id, old_bp, status="active")
    old_closing = CreditAccountRecord(**{**old_active.model_dump(), "status": "closing"})
    new_acct = _acct(org_id, new_bp, status="active")

    # Attempt 1: expire succeeds (to closing), provision fails
    client = MagicMock()
    client.list_credit_accounts = AsyncMock(return_value=[old_active])
    client.expire_credit_account = AsyncMock(side_effect=lambda **kw: _lifecycle_ev(old_active, kw["idempotency_key"]))
    client.provision_credit_account = AsyncMock(side_effect=RuntimeError("transient provision error"))
    ev = _event(
        org_id=org_id,
        sub_id=sub_id,
        period_id=new_bp,
        prev_period_id=old_bp,
        event_type=InternalBillingEventType.SUBSCRIPTION_RENEWED,
        plan_tier="starter",
        idem_key="renew-pf-1",
        sessions=250,
    )
    with pytest.raises(RuntimeError, match="transient provision error"):
        await process_internal_billing_event(_fake_db(sub=sub, period=period), event=ev, tenant=tenant, credit_client=client)
    assert client.expire_credit_account.await_count == 1
    assert client.provision_credit_account.await_count == 1

    # Attempt 2: previous account is now 'closing' -> skip expire; provision succeeds; grant fails
    client.list_credit_accounts = AsyncMock(return_value=[old_closing])
    client.provision_credit_account = AsyncMock(return_value=new_acct)
    client.grant_renewal_credits = AsyncMock(side_effect=RuntimeError("transient grant error"))
    with pytest.raises(RuntimeError, match="transient grant error"):
        await process_internal_billing_event(_fake_db(sub=sub, period=period), event=ev, tenant=tenant, credit_client=client)
    assert client.expire_credit_account.await_count == 1  # NOT called again on closing account
    prov_key_attempt2 = client.provision_credit_account.call_args.kwargs["idempotency_key"]
    grant_key_attempt2 = client.grant_renewal_credits.call_args.kwargs["idempotency_key"]

    # Attempt 3: grant succeeds, session allowance DB commit fails
    client.grant_renewal_credits = AsyncMock(
        side_effect=lambda **kw: _entry(new_acct, kw["amount_credits"], kw["idempotency_key"])
    )
    db_fail = _fake_db(sub=sub, period=period, existing_allowance=None)
    db_fail.commit = AsyncMock(side_effect=RuntimeError("transient session allowance commit error"))
    with pytest.raises(RuntimeError, match="transient session allowance commit error"):
        await process_internal_billing_event(db_fail, event=ev, tenant=tenant, credit_client=client)
    assert client.provision_credit_account.call_args.kwargs["idempotency_key"] == prov_key_attempt2
    assert client.grant_renewal_credits.call_args.kwargs["idempotency_key"] == grant_key_attempt2

    # Attempt 4: full retry completes with identical deterministic keys
    res = await process_internal_billing_event(
        _fake_db(sub=sub, period=period, existing_allowance=None),
        event=ev,
        tenant=tenant,
        credit_client=client,
    )
    assert res.status == "applied"
    assert res.session_allowance_created is True
    assert client.provision_credit_account.call_args.kwargs["idempotency_key"] == prov_key_attempt2
    assert client.grant_renewal_credits.call_args.kwargs["idempotency_key"] == grant_key_attempt2


@pytest.mark.asyncio
async def test_conflicting_idempotency_key_error_propagates() -> None:
    """RPC idempotency conflict (e.g. same key, conflicting payload) must NEVER be swallowed."""
    from app.services.billing.credit_ledger.client import CreditLedgerIdempotencyConflictError

    org_id, sub_id, bp_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    tenant = VerifiedTenantContext(organization_id=org_id, source="system_billing")
    sub = SimpleNamespace(id=sub_id, organization_id=org_id, environment="test", plan_tier="growth")
    period = SimpleNamespace(id=bp_id, organization_id=org_id, subscription_id=sub_id)
    new_acct = _acct(org_id, bp_id)

    client = MagicMock()
    client.provision_credit_account = AsyncMock(return_value=new_acct)
    client.grant_renewal_credits = AsyncMock(
        side_effect=CreditLedgerIdempotencyConflictError("Conflicting grant payload for idempotency key.")
    )
    with pytest.raises(CreditLedgerIdempotencyConflictError):
        await process_internal_billing_event(
            _fake_db(sub=sub, period=period),
            event=_event(org_id=org_id, sub_id=sub_id, period_id=bp_id, plan_tier="growth", idem_key="dup-conflict"),
            tenant=tenant,
            credit_client=client,
        )
