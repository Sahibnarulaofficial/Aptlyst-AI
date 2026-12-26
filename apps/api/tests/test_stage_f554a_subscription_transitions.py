"""Offline tests for Stage F.5.5.4A subscription state transitions."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest

from app.config import Settings
from app.models.subscription import SubscriptionStatus
from app.services.billing.event_queue_service import SUPPORTED_QUEUE_EVENT_TYPES
from app.services.billing.lifecycle_service import (
    InternalBillingEventType,
)
from app.services.billing.subscription_transitions import (
    PAST_DUE_GRACE_HOURS,
    SubscriptionTransitionTenantError,
    apply_subscription_canceled,
    apply_subscription_expired,
    apply_subscription_payment_failed,
    apply_subscription_reactivated,
    is_within_past_due_grace,
)


def _sub(
    *,
    org_id: uuid.UUID | None = None,
    status: SubscriptionStatus = SubscriptionStatus.active,
    environment: str = "test",
    period_end: datetime | None = None,
    past_due_since: datetime | None = None,
    cancel_at_period_end: bool = False,
    canceled_at: datetime | None = None,
    inactive_since: datetime | None = None,
    last_event_at: datetime | None = None,
):
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=org_id or uuid.uuid4(),
        status=status,
        environment=environment,
        current_period_end=period_end,
        past_due_since=past_due_since,
        cancel_at_period_end=cancel_at_period_end,
        canceled_at=canceled_at,
        inactive_since=inactive_since,
        last_webhook_event_at=last_event_at,
    )


def _db_with_pair(sub, db_now: datetime):
    db = MagicMock()
    res = MagicMock()
    res.one_or_none.return_value = (sub, db_now) if sub is not None else None
    db.execute = AsyncMock(return_value=res)
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    return db


def test_default_grace_period_is_3_days_and_72h_boundary() -> None:
    assert Settings.model_fields["billing_grace_period_days"].default == 3
    assert PAST_DUE_GRACE_HOURS == 72

    anchor = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
    assert is_within_past_due_grace(anchor, anchor + timedelta(hours=71, minutes=59, seconds=59)) is True
    assert is_within_past_due_grace(anchor, anchor + timedelta(hours=72)) is False
    assert is_within_past_due_grace(anchor, anchor + timedelta(hours=72, seconds=1)) is False
    assert is_within_past_due_grace(None, anchor) is False


def test_queue_supports_all_four_f554a_event_types() -> None:
    assert {
        InternalBillingEventType.SUBSCRIPTION_PAYMENT_FAILED,
        InternalBillingEventType.SUBSCRIPTION_CANCELED,
        InternalBillingEventType.SUBSCRIPTION_EXPIRED,
        InternalBillingEventType.SUBSCRIPTION_REACTIVATED,
    }.issubset(SUPPORTED_QUEUE_EVENT_TYPES)


@pytest.mark.asyncio
async def test_payment_failure_sets_grace_once_and_ignores_duplicates() -> None:
    t0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
    sub = _sub(status=SubscriptionStatus.active)
    db1 = _db_with_pair(sub, t0)

    r1 = await apply_subscription_payment_failed(
        db1,
        subscription_id=sub.id,
        organization_id=sub.organization_id,
        environment="test",
        effective_at=t0 - timedelta(hours=5),  # skewed worker time ignored; DB clock used
    )
    assert r1.action == "transitioned"
    assert sub.status == SubscriptionStatus.past_due
    assert sub.past_due_since == t0

    # Duplicate failure 10 hours later MUST NOT reset past_due_since
    t1 = t0 + timedelta(hours=10)
    db2 = _db_with_pair(sub, t1)
    r2 = await apply_subscription_payment_failed(
        db2,
        subscription_id=sub.id,
        organization_id=sub.organization_id,
        environment="test",
        effective_at=t1,
    )
    assert r2.action == "no_op_idempotent"
    assert sub.past_due_since == t0


@pytest.mark.asyncio
async def test_cancellation_schedules_period_end_without_removing_access() -> None:
    t0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
    period_end = t0 + timedelta(days=10)
    sub = _sub(status=SubscriptionStatus.active, period_end=period_end)

    r1 = await apply_subscription_canceled(
        _db_with_pair(sub, t0),
        subscription_id=sub.id,
        organization_id=sub.organization_id,
        environment="test",
        effective_at=t0,
    )
    assert r1.action == "transitioned"
    assert sub.status == SubscriptionStatus.active
    assert sub.cancel_at_period_end is True
    assert sub.inactive_since is None

    # Premature expiry before period_end MUST NOT deactivate
    r_premature = await apply_subscription_expired(
        _db_with_pair(sub, period_end - timedelta(seconds=1)),
        subscription_id=sub.id,
        organization_id=sub.organization_id,
        environment="test",
        effective_at=period_end - timedelta(seconds=1),
    )
    assert r_premature.action == "not_yet_expired"
    assert sub.status == SubscriptionStatus.active
    assert sub.inactive_since is None

    # Expiry at period_end transitions to canceled & sets inactive_since exactly once
    r_exp1 = await apply_subscription_expired(
        _db_with_pair(sub, period_end),
        subscription_id=sub.id,
        organization_id=sub.organization_id,
        environment="test",
        effective_at=period_end,
    )
    assert r_exp1.action == "transitioned"
    assert sub.status == SubscriptionStatus.canceled
    assert sub.inactive_since == period_end

    # Duplicate expiry 5 hours later MUST NOT change inactive_since
    r_exp2 = await apply_subscription_expired(
        _db_with_pair(sub, period_end + timedelta(hours=5)),
        subscription_id=sub.id,
        organization_id=sub.organization_id,
        environment="test",
        effective_at=period_end + timedelta(hours=5),
    )
    assert r_exp2.action == "no_op_idempotent"
    assert sub.inactive_since == period_end


@pytest.mark.asyncio
async def test_past_due_expiry_gate_and_reactivation_recovery() -> None:
    t0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
    sub = _sub(status=SubscriptionStatus.past_due, past_due_since=t0)

    # Blocked before 72h grace ends
    r_early = await apply_subscription_expired(
        _db_with_pair(sub, t0 + timedelta(hours=71, minutes=59)),
        subscription_id=sub.id,
        organization_id=sub.organization_id,
        environment="test",
        effective_at=t0 + timedelta(hours=71, minutes=59),
    )
    assert r_early.action == "not_yet_expired"
    assert sub.status == SubscriptionStatus.past_due

    # Payment recovery before grace expiry restores active
    r_rec = await apply_subscription_reactivated(
        _db_with_pair(sub, t0 + timedelta(hours=50)),
        subscription_id=sub.id,
        organization_id=sub.organization_id,
        environment="test",
        effective_at=t0 + timedelta(hours=50),
    )
    assert r_rec.action == "transitioned"
    assert sub.status == SubscriptionStatus.active
    assert sub.past_due_since is None
    assert sub.inactive_since is None

    # Delayed old event cannot overwrite newer state
    r_stale = await apply_subscription_payment_failed(
        _db_with_pair(sub, t0 + timedelta(hours=60)),
        subscription_id=sub.id,
        organization_id=sub.organization_id,
        environment="test",
        effective_at=t0 + timedelta(hours=10),
    )
    assert r_stale.action == "ignored_stale"
    assert sub.status == SubscriptionStatus.active


@pytest.mark.asyncio
async def test_tenant_and_environment_mismatch_fail_closed() -> None:
    t0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
    sub = _sub(status=SubscriptionStatus.active, environment="live")

    # Wrong org (lookup returns None)
    with pytest.raises(SubscriptionTransitionTenantError):
        await apply_subscription_payment_failed(
            _db_with_pair(None, t0),
            subscription_id=sub.id,
            organization_id=uuid.uuid4(),
            environment="live",
            effective_at=t0,
        )

    # Wrong environment
    with pytest.raises(SubscriptionTransitionTenantError):
        await apply_subscription_payment_failed(
            _db_with_pair(sub, t0),
            subscription_id=sub.id,
            organization_id=sub.organization_id,
            environment="test",
            effective_at=t0,
        )


@pytest.mark.asyncio
async def test_past_due_expiry_sets_unpaid_and_reactivation_requires_active_period() -> None:
    from app.services.billing.subscription_transitions import SubscriptionTransitionError

    t0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
    sub = _sub(status=SubscriptionStatus.past_due, past_due_since=t0)

    # Non-payment expiry transitions to `unpaid` (distinct from customer `canceled`)
    r_exp = await apply_subscription_expired(
        _db_with_pair(sub, t0 + timedelta(hours=72)),
        subscription_id=sub.id,
        organization_id=sub.organization_id,
        environment="test",
        effective_at=t0 + timedelta(hours=72),
    )
    assert r_exp.action == "transitioned"
    assert sub.status == SubscriptionStatus.unpaid
    assert sub.inactive_since == t0 + timedelta(hours=72)

    # Reactivating from `unpaid` WITHOUT an active non-expired period MUST fail closed
    db_no_period = MagicMock()
    r1 = MagicMock()
    r1.one_or_none.return_value = (sub, t0 + timedelta(hours=73))
    r2 = MagicMock()
    r2.scalar_one_or_none.return_value = None
    db_no_period.execute = AsyncMock(side_effect=[r1, r2])
    db_no_period.rollback = AsyncMock()
    db_no_period.commit = AsyncMock()
    with pytest.raises(SubscriptionTransitionError, match="active, non-expired billing period"):
        await apply_subscription_reactivated(
            db_no_period,
            subscription_id=sub.id,
            organization_id=sub.organization_id,
            environment="test",
            effective_at=t0 + timedelta(hours=73),
        )
    assert sub.status == SubscriptionStatus.unpaid

    # Reactivating WITH a valid active non-expired period succeeds
    valid_period = SimpleNamespace(
        organization_id=sub.organization_id,
        subscription_id=sub.id,
        is_active=True,
        is_blocked=False,
        period_end=t0 + timedelta(days=30),
    )
    db_ok = MagicMock()
    r3 = MagicMock()
    r3.one_or_none.return_value = (sub, t0 + timedelta(hours=73))
    r4 = MagicMock()
    r4.scalar_one_or_none.return_value = valid_period
    db_ok.execute = AsyncMock(side_effect=[r3, r4])
    db_ok.rollback = AsyncMock()
    db_ok.commit = AsyncMock()
    r_ok = await apply_subscription_reactivated(
        db_ok,
        subscription_id=sub.id,
        organization_id=sub.organization_id,
        environment="test",
        effective_at=t0 + timedelta(hours=73),
    )
    assert r_ok.action == "transitioned"
    assert sub.status == SubscriptionStatus.active
    assert sub.inactive_since is None


@pytest.mark.asyncio
async def test_entitlement_resolver_enforces_exact_72h_past_due_boundary() -> None:
    from unittest.mock import patch
    from app.services.llm.entitlements import (
        BYOKProviderConfig,
        EntitlementBlockReason,
        resolve_organization_llm_entitlement,
    )

    t0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
    org_id = uuid.uuid4()
    sub = _sub(
        org_id=org_id,
        status=SubscriptionStatus.past_due,
        environment="test",
        past_due_since=t0,
    )
    sub.plan_tier = "starter"
    period = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=org_id,
        subscription_id=sub.id,
        plan_tier="starter",
        is_active=True,
        is_blocked=False,
        period_end=t0 + timedelta(days=30),
    )
    byok_cfg = BYOKProviderConfig(provider_name="openai", model_name="gpt-4o-mini", has_valid_key=True)

    def _mock_db():
        db = MagicMock()
        r = MagicMock()
        r.scalars.return_value.all.return_value = [sub]
        db.execute = AsyncMock(return_value=r)
        return db

    with patch("app.services.llm.entitlements.settings") as s:
        s.environment = "test"
        s.billing_grace_period_days = 3

        # 71h59m59s -> ALLOWED
        ok = await resolve_organization_llm_entitlement(
            _mock_db(),
            organization_id=org_id,
            expected_tenant_org_id=org_id,
            billing_period=period,
            byok_config=byok_cfg,
            now=t0 + timedelta(hours=71, minutes=59, seconds=59),
        )
        assert ok.is_allowed is True

        # 72h00m00s -> DENIED (GRACE_PERIOD_EXPIRED)
        at_72 = await resolve_organization_llm_entitlement(
            _mock_db(),
            organization_id=org_id,
            expected_tenant_org_id=org_id,
            billing_period=period,
            byok_config=byok_cfg,
            now=t0 + timedelta(hours=72),
        )
        assert at_72.is_allowed is False
        assert at_72.block_reason == EntitlementBlockReason.GRACE_PERIOD_EXPIRED

        # 72h00m01s -> DENIED (GRACE_PERIOD_EXPIRED)
        after_72 = await resolve_organization_llm_entitlement(
            _mock_db(),
            organization_id=org_id,
            expected_tenant_org_id=org_id,
            billing_period=period,
            byok_config=byok_cfg,
            now=t0 + timedelta(hours=72, seconds=1),
        )
        assert after_72.is_allowed is False
        assert after_72.block_reason == EntitlementBlockReason.GRACE_PERIOD_EXPIRED
