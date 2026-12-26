"""Offline unit tests for Stage F.5.5.4C prepaid session-pack purchase lifecycle."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest

from app.models.prepaid_session_pack_event import PrepaidSessionPackEvent
from app.models.subscription import SubscriptionStatus
from app.services.billing.credit_ledger.contract import VerifiedTenantContext
from app.services.billing.lifecycle_service import (
    BillingLifecycleTenantError,
    BillingLifecycleValidationError,
)
from app.services.billing.session_packs import (
    ADMIN_AUDIENCE,
    PREPAID_SESSION_PACK_POOL_CLAIM,
    SESSION_PACK_GRANT_OP,
    get_organization_session_balance,
    grant_prepaid_session_pack_purchase,
    sign_session_pack_grant_token,
)


def _mock_exec_one(value):
    res = MagicMock()
    res.one_or_none.return_value = value
    res.scalar_one_or_none.return_value = value
    res.scalars.return_value.all.return_value = value if isinstance(value, list) else ([] if value is None else [value])
    return res


def test_prepaid_session_pack_event_model_registered_and_constrained() -> None:
    tbl = PrepaidSessionPackEvent.__table__
    assert tbl.name == "prepaid_session_pack_events"
    constraint_names = {c.name for c in tbl.constraints if c.name}
    assert "fk_prepaid_pack_events_pack_identity" in constraint_names
    assert "uq_prepaid_pack_events_org_idem" in constraint_names
    assert "uq_prepaid_pack_events_org_ref" in constraint_names
    assert "ck_prepaid_pack_events_positive_qty" in constraint_names


def test_sign_session_pack_grant_token_format_and_validation() -> None:
    org_id, sub_id, bp_id, actor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    secret = b"0123456789abcdef0123456789abcdef"
    tok = sign_session_pack_grant_token(
        key_id="ad_test",
        secret_bytes=secret,
        organization_id=org_id,
        subscription_id=sub_id,
        billing_period_id=bp_id,
        granted_sessions=500,
        idempotency_key="idem-pack-1",
        purchase_reference="ref-pack-1",
        actor_user_id=actor_id,
        ttl_seconds=30,
        now_epoch=1_700_000_000,
    )
    prefix, kid, payload_b64, mac_b64 = tok.split(".")
    assert prefix == "v1"
    assert kid == "ad_test"

    padded = payload_b64 + "=" * (-len(payload_b64) % 4)
    payload_bytes = base64.urlsafe_b64decode(padded)
    parts = payload_bytes.decode("utf-8").split("|")
    assert len(parts) == 14
    assert parts[2] == ADMIN_AUDIENCE
    assert parts[3] == SESSION_PACK_GRANT_OP
    assert parts[4] == str(org_id)
    assert parts[5] == str(sub_id)
    assert parts[6] == str(bp_id)
    assert base64.urlsafe_b64decode(parts[7] + "=" * (-len(parts[7]) % 4)).decode() == PREPAID_SESSION_PACK_POOL_CLAIM
    assert parts[8] == "500"
    assert parts[11] == "-"
    assert parts[12] == hashlib.sha256(b"ref-pack-1").hexdigest()
    assert parts[13] == str(actor_id)

    expected_mac = base64.urlsafe_b64encode(
        hmac.new(secret, payload_bytes, hashlib.sha256).digest()
    ).rstrip(b"=").decode("ascii")
    assert mac_b64 == expected_mac

    # Zero, negative, and bool quantities fail closed
    for bad_qty in (0, -10, True):
        with pytest.raises(BillingLifecycleValidationError):
            sign_session_pack_grant_token(
                key_id="ad_test",
                secret_bytes=secret,
                organization_id=org_id,
                subscription_id=sub_id,
                billing_period_id=bp_id,
                granted_sessions=bad_qty,  # type: ignore[arg-type]
                idempotency_key="idem-pack-1",
                purchase_reference="ref-pack-1",
                actor_user_id=actor_id,
            )


@pytest.mark.asyncio
async def test_grant_rejects_invalid_qty_cross_tenant_env_and_inactive_sub() -> None:
    org_id, sub_id, bp_id, actor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    tenant = VerifiedTenantContext(organization_id=org_id, source="system_billing")
    now = datetime.now(timezone.utc)

    # Zero quantity rejected before any DB query
    db = MagicMock()
    billing_db = MagicMock()
    with pytest.raises(BillingLifecycleValidationError):
        await grant_prepaid_session_pack_purchase(
            db, billing_db=billing_db, tenant=tenant,
            subscription_id=sub_id, billing_period_id=bp_id, environment="test",
            granted_sessions=0, purchase_reference="ref-1", idempotency_key="idem-1",
            actor_user_id=actor_id, auth_token="v1.k.p.m",
        )

    # Missing/cross-tenant subscription
    db.execute = AsyncMock(return_value=_mock_exec_one(None))
    with pytest.raises(BillingLifecycleTenantError):
        await grant_prepaid_session_pack_purchase(
            db, billing_db=billing_db, tenant=tenant,
            subscription_id=sub_id, billing_period_id=bp_id, environment="test",
            granted_sessions=50, purchase_reference="ref-1", idempotency_key="idem-1",
            actor_user_id=actor_id, auth_token="v1.k.p.m",
        )

    # Environment mismatch
    sub_live = SimpleNamespace(
        id=sub_id, organization_id=org_id, environment="live",
        status=SubscriptionStatus.active, past_due_since=None,
    )
    db.execute = AsyncMock(return_value=_mock_exec_one((sub_live, now)))
    with pytest.raises(BillingLifecycleTenantError):
        await grant_prepaid_session_pack_purchase(
            db, billing_db=billing_db, tenant=tenant,
            subscription_id=sub_id, billing_period_id=bp_id, environment="test",
            granted_sessions=50, purchase_reference="ref-1", idempotency_key="idem-1",
            actor_user_id=actor_id, auth_token="v1.k.p.m",
        )

    # Inactive subscription rejected
    sub_canceled = SimpleNamespace(
        id=sub_id, organization_id=org_id, environment="test",
        status=SubscriptionStatus.canceled, past_due_since=None,
    )
    db.execute = AsyncMock(return_value=_mock_exec_one((sub_canceled, now)))
    with pytest.raises(BillingLifecycleValidationError):
        await grant_prepaid_session_pack_purchase(
            db, billing_db=billing_db, tenant=tenant,
            subscription_id=sub_id, billing_period_id=bp_id, environment="test",
            granted_sessions=50, purchase_reference="ref-1", idempotency_key="idem-1",
            actor_user_id=actor_id, auth_token="v1.k.p.m",
        )


@pytest.mark.asyncio
async def test_session_balance_reports_preserved_packs_unusable_when_inactive() -> None:
    org_id, bp_id = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(timezone.utc)
    sub_inactive = SimpleNamespace(
        status=SubscriptionStatus.canceled,
        current_period_end=now + timedelta(days=10),
        past_due_since=None,
    )
    period = SimpleNamespace(id=bp_id)
    allowance = SimpleNamespace(granted_sessions=100, consumed_sessions=80)
    pack1 = SimpleNamespace(granted_sessions=50, consumed_sessions=10)
    pack2 = SimpleNamespace(granted_sessions=25, consumed_sessions=0)

    db = MagicMock()
    db.execute = AsyncMock(
        side_effect=[
            _mock_exec_one([sub_inactive]),
            _mock_exec_one(period),
            _mock_exec_one(allowance),
            _mock_exec_one([pack1, pack2]),
        ]
    )
    bal = await get_organization_session_balance(
        db, organization_id=org_id, environment="test", now=now
    )
    assert bal.usable_now is False
    assert bal.included_remaining == 20
    assert bal.prepaid_remaining == 65
    assert bal.active_pack_count == 2
