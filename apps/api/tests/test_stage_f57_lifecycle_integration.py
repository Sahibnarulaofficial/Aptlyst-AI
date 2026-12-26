"""Offline unit tests for Stage F.5.7 lifecycle integration."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

from fastapi import HTTPException
import pytest

from app.models.subscription import SubscriptionStatus
from app.services.billing.credit_ledger.contract import VerifiedTenantContext
from app.services.billing.event_queue_service import (
    SUPPORTED_QUEUE_EVENT_TYPES,
    compute_event_payload_sha256,
)
from app.services.billing.lifecycle_service import (
    BillingLifecycleValidationError,
    InternalBillingEvent,
    InternalBillingEventType,
    process_internal_billing_event,
)
from app.services.billing.trial_lifecycle import enforce_dashboard_mutation_access


def _sp_event(**overrides) -> InternalBillingEvent:
    base = dict(
        event_id=uuid.uuid4(),
        event_type=InternalBillingEventType.SESSION_PACK_PURCHASED,
        organization_id=uuid.uuid4(),
        subscription_id=uuid.uuid4(),
        billing_period_id=uuid.uuid4(),
        plan_tier="starter",
        environment="test",
        effective_at=datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc),
        idempotency_key="sp-idem-1",
        source_reference="sp-src-1",
        actor_user_id=uuid.uuid4(),
        session_pack_quantity=250,
        session_pack_purchase_reference="sp-ref-1",
    )
    base.update(overrides)
    return InternalBillingEvent(**base)


def test_session_pack_purchased_queue_support_validation_and_hash() -> None:
    assert InternalBillingEventType.SESSION_PACK_PURCHASED in SUPPORTED_QUEUE_EVENT_TYPES

    e1 = _sp_event()
    e2 = _sp_event(
        event_id=e1.event_id,
        organization_id=e1.organization_id,
        subscription_id=e1.subscription_id,
        billing_period_id=e1.billing_period_id,
        actor_user_id=e1.actor_user_id,
        session_pack_quantity=500,
    )
    assert compute_event_payload_sha256(e1) != compute_event_payload_sha256(e2)

    for bad_qty in (0, -1, True):
        with pytest.raises(Exception):
            _sp_event(session_pack_quantity=bad_qty)


@pytest.mark.asyncio
async def test_session_pack_event_requires_qty_ref_and_hmac_token() -> None:
    ev_missing_qty = _sp_event(session_pack_quantity=None)
    tenant = VerifiedTenantContext(organization_id=ev_missing_qty.organization_id, source="system_billing")
    with pytest.raises(BillingLifecycleValidationError):
        await process_internal_billing_event(
            MagicMock(), event=ev_missing_qty, tenant=tenant, credit_client=MagicMock()
        )

    ev_ok = _sp_event()
    tenant2 = VerifiedTenantContext(organization_id=ev_ok.organization_id, source="system_billing")
    with pytest.raises(BillingLifecycleValidationError):
        await process_internal_billing_event(
            MagicMock(), event=ev_ok, tenant=tenant2, credit_client=MagicMock()
        )


@pytest.mark.asyncio
async def test_enforce_dashboard_mutation_access_blocks_expired_trial_with_403() -> None:
    org_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    expired_trial = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=org_id,
        plan_tier="free",
        status=SubscriptionStatus.paused,
        current_period_end=now - timedelta(days=1),
        past_due_since=None,
    )
    res = MagicMock()
    res.scalars.return_value.all.return_value = [expired_trial]
    db = MagicMock()
    db.execute = AsyncMock(return_value=res)

    with pytest.raises(HTTPException) as exc_info:
        await enforce_dashboard_mutation_access(db, organization_id=org_id)
    assert exc_info.value.status_code == 403
    assert "read-only" in str(exc_info.value.detail).lower()

    # Active paid sub allowed
    paid_sub = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=org_id,
        plan_tier="starter",
        status=SubscriptionStatus.active,
        current_period_end=now + timedelta(days=20),
        past_due_since=None,
    )
    res_paid = MagicMock()
    res_paid.scalars.return_value.all.return_value = [paid_sub, expired_trial]
    db.execute = AsyncMock(return_value=res_paid)
    decision = await enforce_dashboard_mutation_access(db, organization_id=org_id)
    assert decision.can_mutate is True
    assert decision.is_paid is True
