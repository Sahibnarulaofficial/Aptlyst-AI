"""Offline tests for Stage F.5.5.4B purchased Aptlyst Credit top-up lifecycle."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

from pydantic import ValidationError
import pytest

from app.models.subscription import SubscriptionStatus
from app.services.billing.credit_conversion import MAX_MICRO_CREDITS, MICRO_CREDITS_PER_CREDIT
from app.services.billing.credit_ledger.contract import (
    CreditAccountRecord,
    CreditLedgerEntryRecord,
    CreditLifecycleEventRecord,
    VerifiedTenantContext,
)
from app.services.billing.event_queue_service import (
    SUPPORTED_QUEUE_EVENT_TYPES,
    compute_event_payload_sha256,
)
from app.services.billing.lifecycle_service import (
    BillingLifecycleTenantError,
    BillingLifecycleValidationError,
    InternalBillingEvent,
    InternalBillingEventType,
    process_internal_billing_event,
)
from app.services.billing.purchased_credits import (
    PURCHASED_EXPIRY_DAYS,
    expire_inactive_purchased_credits,
    grant_purchased_top_up,
    is_purchased_credit_expiry_due,
)


def _purchased_acct(org_id: uuid.UUID, bp_id: uuid.UUID, status: str = "active") -> CreditAccountRecord:
    ts = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)
    return CreditAccountRecord(
        id=uuid.uuid4(),
        organization_id=org_id,
        billing_period_id=bp_id,
        pool_type="purchased",
        status=status,
        granted_credits=500 * MICRO_CREDITS_PER_CREDIT,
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
        pool_type="purchased",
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
        pool_type="purchased",
        event_type="expired_to_closed",
        new_status="closed",
        expired_amount=acct.granted_credits,
        idempotency_key=idem_key,
        context_fingerprint="b" * 64,
        auth_key_id="k1",
        actor_role="aptlyst_billing",
        created_at=datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc),
    )


def _top_up_event(
    *,
    org_id: uuid.UUID,
    sub_id: uuid.UUID,
    bp_id: uuid.UUID,
    amount: int | None = 500 * MICRO_CREDITS_PER_CREDIT,
    env: str = "test",
    idem_key: str = "topup-1",
) -> InternalBillingEvent:
    return InternalBillingEvent(
        event_id=uuid.uuid4(),
        event_type=InternalBillingEventType.TOP_UP_PURCHASED,
        organization_id=org_id,
        subscription_id=sub_id,
        billing_period_id=bp_id,
        plan_tier="starter",
        environment=env,  # type: ignore[arg-type]
        effective_at=datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc),
        idempotency_key=idem_key,
        source_reference="order-123",
        actor_user_id=uuid.uuid4(),
        top_up_micro_credits=amount,
    )


def _db_sub_period(sub, db_now: datetime, period=None):
    db = MagicMock()
    r1 = MagicMock()
    r1.one_or_none.return_value = (sub, db_now) if sub is not None else None
    r2 = MagicMock()
    r2.scalar_one_or_none.return_value = period
    db.execute = AsyncMock(side_effect=[r1, r2])
    db.rollback = AsyncMock()
    db.commit = AsyncMock()
    return db


def test_purchased_expiry_boundary_and_event_validation() -> None:
    assert PURCHASED_EXPIRY_DAYS == 10
    assert InternalBillingEventType.TOP_UP_PURCHASED in SUPPORTED_QUEUE_EVENT_TYPES

    anchor = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
    assert is_purchased_credit_expiry_due(None, anchor) is False
    assert is_purchased_credit_expiry_due(anchor, anchor + timedelta(days=9, hours=23, minutes=59, seconds=59)) is False
    assert is_purchased_credit_expiry_due(anchor, anchor + timedelta(days=10)) is True
    assert is_purchased_credit_expiry_due(anchor, anchor + timedelta(days=10, seconds=1)) is True

    org_id, sub_id, bp_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    for bad in (0, -1, True, MAX_MICRO_CREDITS + 1):
        with pytest.raises(ValidationError):
            _top_up_event(org_id=org_id, sub_id=sub_id, bp_id=bp_id, amount=bad)  # type: ignore[arg-type]

    # Payload hash tracks top_up_micro_credits (same key + different amount => conflict!)
    e1 = _top_up_event(org_id=org_id, sub_id=sub_id, bp_id=bp_id, amount=100)
    e2 = InternalBillingEvent(**{**e1.model_dump(), "top_up_micro_credits": 200})
    assert compute_event_payload_sha256(e1) != compute_event_payload_sha256(e2)


@pytest.mark.asyncio
async def test_valid_top_up_grant_via_lifecycle_service_and_idempotent_keys() -> None:
    org_id, sub_id, bp_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    now = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)
    tenant = VerifiedTenantContext(organization_id=org_id, source="system_billing")
    sub = SimpleNamespace(id=sub_id, organization_id=org_id, environment="test", status=SubscriptionStatus.active, past_due_since=None)
    period = SimpleNamespace(id=bp_id, organization_id=org_id, subscription_id=sub_id, is_active=True, is_blocked=False)
    acct = _purchased_acct(org_id, bp_id)

    client = MagicMock()
    client.provision_credit_account = AsyncMock(return_value=acct)
    client.grant_renewal_credits = AsyncMock(side_effect=lambda **kw: _entry(acct, kw["amount_credits"], kw["idempotency_key"]))
    ev = _top_up_event(org_id=org_id, sub_id=sub_id, bp_id=bp_id, amount=500 * MICRO_CREDITS_PER_CREDIT, idem_key="tu-42")

    res = await process_internal_billing_event(
        _db_sub_period(sub, now, period),
        event=ev,
        tenant=tenant,
        credit_client=client,
    )
    assert res.status == "applied"
    assert res.credits_granted_micros == 500 * MICRO_CREDITS_PER_CREDIT
    assert client.provision_credit_account.call_args.kwargs["pool_type"] == "purchased"
    assert client.provision_credit_account.call_args.kwargs["idempotency_key"] == "prov_topup:tu-42:purchased"
    assert client.grant_renewal_credits.call_args.kwargs["pool_type"] == "purchased"
    assert client.grant_renewal_credits.call_args.kwargs["idempotency_key"] == "grant_topup:tu-42:purchased"


@pytest.mark.asyncio
async def test_top_up_rejects_cross_tenant_cross_env_missing_amount_and_inactive_sub() -> None:
    org_id, other_org, sub_id, bp_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    now = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)
    tenant = VerifiedTenantContext(organization_id=org_id, source="system_billing")
    client = MagicMock()
    client.provision_credit_account = AsyncMock()

    with pytest.raises(BillingLifecycleTenantError):
        await grant_purchased_top_up(
            _db_sub_period(None, now),
            event=_top_up_event(org_id=other_org, sub_id=sub_id, bp_id=bp_id),
            tenant=tenant,
            credit_client=client,
        )

    with pytest.raises(BillingLifecycleValidationError):
        await grant_purchased_top_up(
            _db_sub_period(None, now),
            event=_top_up_event(org_id=org_id, sub_id=sub_id, bp_id=bp_id, amount=None),
            tenant=tenant,
            credit_client=client,
        )

    sub_live = SimpleNamespace(id=sub_id, organization_id=org_id, environment="live", status=SubscriptionStatus.active, past_due_since=None)
    with pytest.raises(BillingLifecycleTenantError):
        await grant_purchased_top_up(
            _db_sub_period(sub_live, now),
            event=_top_up_event(org_id=org_id, sub_id=sub_id, bp_id=bp_id, env="test"),
            tenant=tenant,
            credit_client=client,
        )

    sub_canceled = SimpleNamespace(id=sub_id, organization_id=org_id, environment="test", status=SubscriptionStatus.canceled, past_due_since=None)
    with pytest.raises(BillingLifecycleValidationError):
        await grant_purchased_top_up(
            _db_sub_period(sub_canceled, now),
            event=_top_up_event(org_id=org_id, sub_id=sub_id, bp_id=bp_id, env="test"),
            tenant=tenant,
            credit_client=client,
        )
    assert client.provision_credit_account.await_count == 0


@pytest.mark.asyncio
async def test_expire_inactive_purchased_credits_respects_10d_boundary_and_idempotency() -> None:
    org_id, sub_id, bp_id, actor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    tenant = VerifiedTenantContext(organization_id=org_id, source="system_billing")
    inactive_at = datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc)
    active_acct = _purchased_acct(org_id, bp_id, status="active")
    closed_acct = _purchased_acct(org_id, bp_id, status="closed")

    client = MagicMock()
    client.list_credit_accounts = AsyncMock(return_value=[active_acct])
    client.expire_inactive_purchased_account = AsyncMock(
        side_effect=lambda **kw: _lifecycle_ev(active_acct, kw["idempotency_key"])
    )

    # 1. Active (even with cancel_at_period_end) -> not_inactive
    sub_active = SimpleNamespace(id=sub_id, organization_id=org_id, environment="test", status=SubscriptionStatus.active, inactive_since=None)
    r_act = await expire_inactive_purchased_credits(
        _db_sub_period(sub_active, inactive_at + timedelta(days=20)),
        subscription_id=sub_id,
        organization_id=org_id,
        environment="test",
        billing_period_id=bp_id,
        actor_user_id=actor_id,
        tenant=tenant,
        credit_client=client,
    )
    assert r_act.status == "not_inactive"
    assert client.expire_inactive_purchased_account.await_count == 0

    # 2. Past-due during grace -> not_inactive
    sub_pd = SimpleNamespace(id=sub_id, organization_id=org_id, environment="test", status=SubscriptionStatus.past_due, inactive_since=None)
    r_pd = await expire_inactive_purchased_credits(
        _db_sub_period(sub_pd, inactive_at + timedelta(days=2)),
        subscription_id=sub_id,
        organization_id=org_id,
        environment="test",
        billing_period_id=bp_id,
        actor_user_id=actor_id,
        tenant=tenant,
        credit_client=client,
    )
    assert r_pd.status == "not_inactive"
    assert client.expire_inactive_purchased_account.await_count == 0

    # 3. Inactive at 9d23h59m59s -> not_yet_expired
    sub_inact = SimpleNamespace(id=sub_id, organization_id=org_id, environment="test", status=SubscriptionStatus.canceled, inactive_since=inactive_at)
    r_early = await expire_inactive_purchased_credits(
        _db_sub_period(sub_inact, inactive_at + timedelta(days=9, hours=23, minutes=59, seconds=59)),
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

    # 4. Inactive at exactly 10d -> expires permanently
    r_exp = await expire_inactive_purchased_credits(
        _db_sub_period(sub_inact, inactive_at + timedelta(days=10)),
        subscription_id=sub_id,
        organization_id=org_id,
        environment="test",
        billing_period_id=bp_id,
        actor_user_id=actor_id,
        tenant=tenant,
        credit_client=client,
    )
    assert r_exp.status == "expired"
    assert len(r_exp.expired_events) == 1
    assert client.expire_inactive_purchased_account.await_count == 1
    assert client.expire_inactive_purchased_account.call_args.kwargs["subscription_id"] == sub_id

    # 5. Duplicate expiry after account closed -> no_active_accounts (zero double-expiry)
    client.list_credit_accounts = AsyncMock(return_value=[closed_acct])
    r_dup = await expire_inactive_purchased_credits(
        _db_sub_period(sub_inact, inactive_at + timedelta(days=11)),
        subscription_id=sub_id,
        organization_id=org_id,
        environment="test",
        billing_period_id=bp_id,
        actor_user_id=actor_id,
        tenant=tenant,
        credit_client=client,
    )
    assert r_dup.status == "no_active_accounts"
    assert client.expire_inactive_purchased_account.await_count == 1


@pytest.mark.asyncio
async def test_sweep_isolates_per_subscription_failures_and_validates_limit() -> None:
    from unittest.mock import patch
    from app.services.billing.purchased_credits import sweep_expired_purchased_credits

    actor_id = uuid.uuid4()
    with pytest.raises(BillingLifecycleValidationError):
        await sweep_expired_purchased_credits(MagicMock(), actor_user_id=actor_id, credit_client=MagicMock(), limit=0)

    s1, o1, b1 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    s2, o2, b2 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    db = MagicMock()
    res = MagicMock()
    res.all.return_value = [(s1, o1, "test", b1), (s2, o2, "test", b2)]
    db.execute = AsyncMock(return_value=res)
    db.rollback = AsyncMock()

    ok_result = SimpleNamespace(status="expired", subscription_id=s2)
    with patch(
        "app.services.billing.purchased_credits.expire_inactive_purchased_credits",
        new=AsyncMock(side_effect=[RuntimeError("org1 boom"), ok_result]),
    ):
        outcomes = await sweep_expired_purchased_credits(
            db, actor_user_id=actor_id, credit_client=MagicMock(), limit=10
        )
    assert len(outcomes) == 2
    assert isinstance(outcomes[0], RuntimeError)
    assert outcomes[1] is ok_result


@pytest.mark.asyncio
async def test_documents_toctou_window_between_local_lock_release_and_expiry_rpc() -> None:
    """Deterministic proof of the F.5.5.4B TOCTOU race window:

    Between `await db.rollback()` (releasing the local `subscriptions` FOR UPDATE lock)
    and calling `credit_client.expire_credit_account(...)`, a concurrent reactivation
    could commit `status='active', inactive_since=NULL`. Because the existing RPC
    (`billing_ledger.expire_credit_account`) does NOT re-check `subscriptions.inactive_since`
    under the same DB lock, closing this window requires a dedicated atomic DB-side RPC.
    """
    org_id, sub_id, bp_id, actor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    tenant = VerifiedTenantContext(organization_id=org_id, source="system_billing")
    inactive_at = datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc)
    sub = SimpleNamespace(
        id=sub_id,
        organization_id=org_id,
        environment="test",
        status=SubscriptionStatus.canceled,
        inactive_since=inactive_at,
    )
    acct = _purchased_acct(org_id, bp_id, status="active")

    async def _simulate_concurrent_reactivation_after_rollback():
        sub.status = SubscriptionStatus.active
        sub.inactive_since = None

    db = _db_sub_period(sub, inactive_at + timedelta(days=10, seconds=1))
    db.rollback = AsyncMock(side_effect=_simulate_concurrent_reactivation_after_rollback)

    client = MagicMock()
    client.list_credit_accounts = AsyncMock(return_value=[acct])
    client.expire_inactive_purchased_account = AsyncMock(
        side_effect=RuntimeError("subscription_not_inactive")
    )

    res = await expire_inactive_purchased_credits(
        db,
        subscription_id=sub_id,
        organization_id=org_id,
        environment="test",
        billing_period_id=bp_id,
        actor_user_id=actor_id,
        tenant=tenant,
        credit_client=client,
    )
    # Atomic RPC rejects stale expiry after concurrent reactivation!
    assert sub.status == SubscriptionStatus.active
    assert res.status == "not_inactive"
    assert client.expire_inactive_purchased_account.await_count == 1
