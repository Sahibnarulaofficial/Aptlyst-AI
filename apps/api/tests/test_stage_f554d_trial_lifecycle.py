"""Offline unit tests for Stage F.5.5.4D free-trial lifecycle & read-only guard."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest

from app.models.subscription import SubscriptionStatus
from app.services.billing.trial_lifecycle import (
    FREE_TRIAL_DURATION_DAYS,
    TrialEntitlementRequiredError,
    TrialLifecycleValidationError,
    expire_free_trial,
    require_dashboard_mutation_entitlement,
    resolve_dashboard_access,
    sweep_expired_free_trials,
)


def _mock_scalars(items):
    res = MagicMock()
    res.scalars.return_value.all.return_value = items
    res.scalar_one.return_value = items
    return res


@pytest.mark.asyncio
async def test_trial_duration_is_7_days_and_dashboard_read_only_after_expiry() -> None:
    assert FREE_TRIAL_DURATION_DAYS == 7
    org_id = uuid.uuid4()
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)

    # 1. Active trial 1 second before expiry -> read + mutate
    active_trial = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=org_id,
        plan_tier="free",
        status=SubscriptionStatus.trialing,
        current_period_end=now + timedelta(seconds=1),
        past_due_since=None,
    )
    db = MagicMock()
    db.execute = AsyncMock(return_value=_mock_scalars([active_trial]))
    d_active = await resolve_dashboard_access(db, organization_id=org_id, environment="test", now=now)
    assert (d_active.can_read, d_active.can_mutate, d_active.is_read_only, d_active.is_trial) == (
        True, True, False, True
    )

    # 2. Expired trial at exact boundary -> read-only; mutation guard raises
    expired_trial = SimpleNamespace(
        id=active_trial.id,
        organization_id=org_id,
        plan_tier="free",
        status=SubscriptionStatus.trialing,
        current_period_end=now,
        past_due_since=None,
    )
    db.execute = AsyncMock(return_value=_mock_scalars([expired_trial]))
    d_exp = await resolve_dashboard_access(db, organization_id=org_id, environment="test", now=now)
    assert (d_exp.can_read, d_exp.can_mutate, d_exp.is_read_only, d_exp.reason) == (
        True, False, True, "trial_expired_read_only"
    )
    db.execute = AsyncMock(return_value=_mock_scalars([expired_trial]))
    with pytest.raises(TrialEntitlementRequiredError):
        await require_dashboard_mutation_entitlement(db, organization_id=org_id, environment="test", now=now)


@pytest.mark.asyncio
async def test_paid_subscription_takes_precedence_over_expired_trial() -> None:
    org_id = uuid.uuid4()
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    expired_trial = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=org_id,
        plan_tier="free",
        status=SubscriptionStatus.paused,
        current_period_end=now - timedelta(days=2),
        past_due_since=None,
    )
    paid_active = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=org_id,
        plan_tier="starter",
        status=SubscriptionStatus.active,
        current_period_end=now + timedelta(days=20),
        past_due_since=None,
    )
    db = MagicMock()
    db.execute = AsyncMock(return_value=_mock_scalars([paid_active, expired_trial]))
    decision = await resolve_dashboard_access(db, organization_id=org_id, environment="test", now=now)
    assert (decision.can_read, decision.can_mutate, decision.is_paid, decision.is_trial) == (
        True, True, True, False
    )

    # Delayed expiry worker MUST NOT deactivate the valid paid subscription
    db.execute = AsyncMock(
        side_effect=[
            _mock_scalars(now),
            _mock_scalars([paid_active, expired_trial]),
        ]
    )
    exp_res = await expire_free_trial(db, organization_id=org_id, environment="test", now=now)
    assert exp_res.status == "paid_subscription_active"
    assert paid_active.status == SubscriptionStatus.active


@pytest.mark.asyncio
async def test_sweep_validates_limit() -> None:
    db = MagicMock()
    for bad in (0, -5, 501, True):
        with pytest.raises(TrialLifecycleValidationError):
            await sweep_expired_free_trials(db, limit=bad)  # type: ignore[arg-type]
