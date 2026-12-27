"""Offline tests for Stage F.6.4 test-mode Razorpay-to-Billing Lifecycle Bridge.

Uses controlled test-only fixtures and explicit `TestModeSkuCatalog` — zero
hardcoded production prices, zero live Razorpay calls.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest

from app.services.billing.event_queue_service import EventRegistrationOutcome, EventRegistrationResult
from app.services.billing.razorpay.lifecycle_bridge import (
    BRIDGE_WORKER_EVENT_TYPES,
    RazorpayBridgeEnvironmentError,
    RazorpayBridgeTenantError,
    RazorpayBridgeValidationError,
    TestModeAddOnSku,
    TestModePlanSku,
    TestModeSkuCatalog,
    bridge_staged_razorpay_event,
    bridge_verified_razorpay_webhook,
    create_razorpay_bridge_worker_handler,
    register_razorpay_bridge_handlers,
)
from app.services.billing.razorpay.webhook_engine import (
    ClaimedWebhookEvent,
    RazorpayPayloadValidationError,
    RazorpayScopeMismatchError,
    RazorpayWebhookDispatcher,
    RazorpayWebhookReconciliationConflictError,
)
from app.services.billing.razorpay.webhook_ingress import RazorpayWebhookSignatureVerificationError

_TEST_SECRET = "test_only_webhook_secret_32bytes_min!"

_TEST_CATALOG = TestModeSkuCatalog(
    plans={
        "plan_test_starter": TestModePlanSku(
            provider_plan_id="plan_test_starter",
            plan_tier="starter",
            expected_amount_minor_units=9900,
            expected_currency="INR",
        ),
    },
    addons={
        "sku_test_topup": TestModeAddOnSku(
            sku_code="sku_test_topup",
            sku_type="credit_top_up",
            expected_amount_minor_units=5000,
            expected_currency="INR",
            top_up_micro_credits=500_000_000,
        ),
        "sku_test_pack": TestModeAddOnSku(
            sku_code="sku_test_pack",
            sku_type="session_pack",
            expected_amount_minor_units=4000,
            expected_currency="INR",
            session_pack_quantity=25,
        ),
    },
)


def _sign(raw: bytes) -> str:
    return hmac.new(_TEST_SECRET.encode("utf-8"), raw, hashlib.sha256).hexdigest()


def _make_payload(event: str, *, event_id: str = "evt_test_1", extra_payload: dict | None = None) -> bytes:
    payload_dict = extra_payload or {}
    body = {
        "entity": "event",
        "account_id": "default",
        "id": event_id,
        "event": event,
        "contains": list(payload_dict.keys()) or ["payment"],
        "created_at": 1766700000,
        "payload": payload_dict,
    }
    return json.dumps(body, separators=(",", ":")).encode("utf-8")


def _scalar_result(val: object) -> MagicMock:
    res = MagicMock()
    res.scalar_one_or_none.return_value = val
    scalars = MagicMock()
    scalars.all.return_value = val if isinstance(val, list) else ([] if val is None else [val])
    res.scalars.return_value = scalars
    return res


def _db_with_sub_and_period(org_id: uuid.UUID, sub_id: uuid.UUID, bp_id: uuid.UUID, *, env: str = "test", tier: str = "starter") -> AsyncMock:
    sub = SimpleNamespace(
        id=sub_id,
        organization_id=org_id,
        environment=env,
        plan_tier=tier,
        provider_plan_id="plan_test_starter",
    )
    bp = SimpleNamespace(id=bp_id, organization_id=org_id, subscription_id=sub_id)
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_scalar_result(sub), _scalar_result(bp)])
    return db


@pytest.mark.asyncio
async def test_bridge_rejects_live_environment_and_invalid_signature() -> None:
    org_id, sub_id, bp_id, actor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    raw = _make_payload("subscription.activated")

    with pytest.raises(RazorpayBridgeEnvironmentError):
        await bridge_verified_razorpay_webhook(
            AsyncMock(),
            raw_payload=raw,
            sig_header=_sign(raw),
            environment="live",
            organization_id=org_id,
            subscription_id=sub_id,
            billing_period_id=bp_id,
            actor_user_id=actor_id,
            sku_catalog=_TEST_CATALOG,
        )

    with patch("app.services.billing.razorpay.lifecycle_bridge.verify_razorpay_webhook_signature", side_effect=RazorpayWebhookSignatureVerificationError("bad sig")):
        with pytest.raises(RazorpayWebhookSignatureVerificationError):
            await bridge_verified_razorpay_webhook(
                AsyncMock(),
                raw_payload=raw,
                sig_header="invalid_sig",
                environment="test",
                organization_id=org_id,
                subscription_id=sub_id,
                billing_period_id=bp_id,
                actor_user_id=actor_id,
                sku_catalog=_TEST_CATALOG,
            )


@pytest.mark.asyncio
async def test_bridge_rejects_uncaptured_amount_currency_and_sku_mismatch() -> None:
    org_id, sub_id, bp_id, actor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    with patch("app.services.billing.razorpay.lifecycle_bridge.verify_razorpay_webhook_signature"):
        # Uncaptured payment (authorized) rejected
        raw_auth = _make_payload(
            "subscription.activated",
            extra_payload={
                "subscription": {"entity": {"id": "sub_rzp_test_1", "plan_id": "plan_test_starter"}},
                "payment": {"entity": {"id": "pay_1", "status": "authorized", "amount": 9900, "currency": "INR"}},
            },
        )
        with pytest.raises(RazorpayBridgeValidationError, match="not eligible"):
            await bridge_verified_razorpay_webhook(
                _db_with_sub_and_period(org_id, sub_id, bp_id),
                raw_payload=raw_auth,
                sig_header="ok",
                environment="test",
                organization_id=org_id,
                subscription_id=sub_id,
                billing_period_id=bp_id,
                actor_user_id=actor_id,
                sku_catalog=_TEST_CATALOG,
            )

        # Amount mismatch rejected
        raw_amt = _make_payload(
            "subscription.charged",
            extra_payload={
                "subscription": {"entity": {"id": "sub_rzp_test_1", "plan_id": "plan_test_starter"}},
                "payment": {"entity": {"id": "pay_2", "status": "captured", "amount": 100, "currency": "INR"}},
            },
        )
        with pytest.raises(RazorpayBridgeValidationError, match="amount mismatch"):
            await bridge_verified_razorpay_webhook(
                _db_with_sub_and_period(org_id, sub_id, bp_id),
                raw_payload=raw_amt,
                sig_header="ok",
                environment="test",
                organization_id=org_id,
                subscription_id=sub_id,
                billing_period_id=bp_id,
                actor_user_id=actor_id,
                sku_catalog=_TEST_CATALOG,
            )

        # Currency mismatch rejected
        raw_cur = _make_payload(
            "subscription.charged",
            extra_payload={
                "subscription": {"entity": {"id": "sub_rzp_test_1", "plan_id": "plan_test_starter"}},
                "payment": {"entity": {"id": "pay_3", "status": "captured", "amount": 9900, "currency": "USD"}},
            },
        )
        with pytest.raises(RazorpayBridgeValidationError, match="currency mismatch"):
            await bridge_verified_razorpay_webhook(
                _db_with_sub_and_period(org_id, sub_id, bp_id),
                raw_payload=raw_cur,
                sig_header="ok",
                environment="test",
                organization_id=org_id,
                subscription_id=sub_id,
                billing_period_id=bp_id,
                actor_user_id=actor_id,
                sku_catalog=_TEST_CATALOG,
            )

        # Missing SKU fails closed
        raw_sku = _make_payload(
            "order.paid",
            extra_payload={
                "payment": {"entity": {"id": "pay_4", "subscription_id": "sub_rzp_test_1", "status": "captured", "amount": 5000, "currency": "INR", "notes": {"sku_code": "unknown"}}},
            },
        )
        with pytest.raises(RazorpayBridgeValidationError, match="Unconfigured"):
            await bridge_verified_razorpay_webhook(
                _db_with_sub_and_period(org_id, sub_id, bp_id),
                raw_payload=raw_sku,
                sig_header="ok",
                environment="test",
                organization_id=org_id,
                subscription_id=sub_id,
                billing_period_id=bp_id,
                actor_user_id=actor_id,
                sku_catalog=_TEST_CATALOG,
            )


@pytest.mark.asyncio
async def test_bridge_maps_activation_topup_pack_refund_and_replay() -> None:
    org_id, sub_id, bp_id, actor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    reg_ok = EventRegistrationResult(
        outcome=EventRegistrationOutcome.REGISTERED,
        event_id=uuid.uuid4(),
        payload_sha256="a" * 64,
        status="received",
    )
    reg_dup = EventRegistrationResult(
        outcome=EventRegistrationOutcome.REPLAY_APPLIED,
        event_id=reg_ok.event_id,
        payload_sha256="a" * 64,
        status="applied",
    )

    def _fake_ingest(_db, *, event_id, event_type, payload, merchant_account_id, environment):
        return (
            SimpleNamespace(
                id=uuid.uuid4(),
                provider="razorpay",
                merchant_account_id=merchant_account_id,
                environment=environment,
                provider_event_id=event_id,
                event_type=event_type,
                payload=payload,
                signature_verified=True,
                lease_token=None,
                locked_by=None,
            ),
            True,
        )

    with (
        patch("app.services.billing.razorpay.lifecycle_bridge.verify_razorpay_webhook_signature"),
        patch(
            "app.services.billing.razorpay.lifecycle_bridge.ingest_razorpay_webhook_event",
            new=AsyncMock(side_effect=_fake_ingest),
        ) as mock_ingest,
        patch(
            "app.services.billing.razorpay.lifecycle_bridge.register_internal_billing_event",
            new=AsyncMock(side_effect=[reg_ok, reg_dup, reg_ok, reg_ok]),
        ) as mock_reg,
    ):
        # 1. Activation
        raw_act = _make_payload(
            "subscription.activated",
            event_id="evt_act_1",
            extra_payload={
                "subscription": {"entity": {"id": "sub_rzp_test_1", "plan_id": "plan_test_starter"}},
                "payment": {"entity": {"id": "pay_act_1", "status": "captured", "amount": 9900, "currency": "INR"}},
            },
        )
        r1 = await bridge_verified_razorpay_webhook(
            _db_with_sub_and_period(org_id, sub_id, bp_id),
            raw_payload=raw_act,
            sig_header="ok",
            environment="test",
            organization_id=org_id,
            subscription_id=sub_id,
            billing_period_id=bp_id,
            actor_user_id=actor_id,
            sku_catalog=_TEST_CATALOG,
        )
        assert r1.action == "enqueued"

        # 2. Duplicate replay
        r2 = await bridge_verified_razorpay_webhook(
            _db_with_sub_and_period(org_id, sub_id, bp_id),
            raw_payload=raw_act,
            sig_header="ok",
            environment="test",
            organization_id=org_id,
            subscription_id=sub_id,
            billing_period_id=bp_id,
            actor_user_id=actor_id,
            sku_catalog=_TEST_CATALOG,
        )
        assert r2.action == "replayed"

        # 3. Credit top-up order.paid
        raw_topup = _make_payload(
            "order.paid",
            event_id="evt_topup_1",
            extra_payload={
                "payment": {"entity": {"id": "pay_topup_1", "subscription_id": "sub_rzp_test_1", "status": "captured", "amount": 5000, "currency": "INR", "notes": {"sku_code": "sku_test_topup"}}},
            },
        )
        r3 = await bridge_verified_razorpay_webhook(
            _db_with_sub_and_period(org_id, sub_id, bp_id),
            raw_payload=raw_topup,
            sig_header="ok",
            environment="test",
            organization_id=org_id,
            subscription_id=sub_id,
            billing_period_id=bp_id,
            actor_user_id=actor_id,
            sku_catalog=_TEST_CATALOG,
        )
        assert r3.action == "enqueued"
        assert mock_reg.await_args_list[2].kwargs["event"].event_type.value == "top_up_purchased"

        # 4. Session pack order.paid
        raw_pack = _make_payload(
            "order.paid",
            event_id="evt_pack_1",
            extra_payload={
                "payment": {"entity": {"id": "pay_pack_1", "subscription_id": "sub_rzp_test_1", "status": "captured", "amount": 4000, "currency": "INR", "notes": {"sku_code": "sku_test_pack"}}},
            },
        )
        r4 = await bridge_verified_razorpay_webhook(
            _db_with_sub_and_period(org_id, sub_id, bp_id),
            raw_payload=raw_pack,
            sig_header="ok",
            environment="test",
            organization_id=org_id,
            subscription_id=sub_id,
            billing_period_id=bp_id,
            actor_user_id=actor_id,
            sku_catalog=_TEST_CATALOG,
        )
        assert r4.action == "enqueued"
        assert mock_reg.await_args_list[3].kwargs["event"].event_type.value == "session_pack_purchased"

        # 5. Refund event without resolvable payment is staged as unassociated reconciliation
        raw_ref = _make_payload("refund.processed", event_id="evt_ref_1")
        ref_db = AsyncMock()
        ref_db.execute = AsyncMock(return_value=_scalar_result(None))
        r5 = await bridge_verified_razorpay_webhook(
            ref_db,
            raw_payload=raw_ref,
            sig_header="ok",
            environment="test",
            organization_id=org_id,
            subscription_id=sub_id,
            billing_period_id=bp_id,
            actor_user_id=actor_id,
            sku_catalog=_TEST_CATALOG,
        )
        assert r5.action == "deferred_unassociated_reconciliation"
        assert r5.webhook_staged is True
        assert mock_ingest.await_count == 5
        assert mock_reg.await_count == 4


@pytest.mark.asyncio
async def test_bridge_rejects_unmatched_tenant_and_non_test_subscription() -> None:
    org_id, sub_id, bp_id, actor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    raw = _make_payload("payment.failed", event_id="evt_fail_1")

    with patch("app.services.billing.razorpay.lifecycle_bridge.verify_razorpay_webhook_signature"):
        db_missing = AsyncMock()
        db_missing.execute = AsyncMock(return_value=_scalar_result(None))
        with pytest.raises(RazorpayBridgeTenantError):
            await bridge_verified_razorpay_webhook(
                db_missing,
                raw_payload=raw,
                sig_header="ok",
                environment="test",
                organization_id=org_id,
                subscription_id=sub_id,
                billing_period_id=bp_id,
                actor_user_id=actor_id,
                sku_catalog=_TEST_CATALOG,
            )

        with pytest.raises(RazorpayBridgeEnvironmentError):
            db_live = _db_with_sub_and_period(org_id, sub_id, bp_id, env="live")
            raw_live = _make_payload(
                "payment.failed",
                event_id="evt_fail_live",
                extra_payload={"subscription": {"entity": {"id": "sub_live_1"}}},
            )
            await bridge_verified_razorpay_webhook(
                db_live,
                raw_payload=raw_live,
                sig_header="ok",
                environment="test",
                organization_id=org_id,
                subscription_id=sub_id,
                billing_period_id=bp_id,
                actor_user_id=actor_id,
                sku_catalog=_TEST_CATALOG,
            )


def _make_claimed(
    event_type: str,
    *,
    environment: str = "test",
    signature_verified: bool = True,
    provider_event_id: str = "evt_worker_1",
    payload: dict | None = None,
) -> ClaimedWebhookEvent:
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    return ClaimedWebhookEvent(
        event_id=uuid.uuid4(),
        provider="razorpay",
        merchant_account_id="test_merchant",
        environment=environment,
        provider_event_id=provider_event_id,
        event_type=event_type,
        payload=payload
        or {
            "entity": "event",
            "account_id": "test_merchant",
            "id": provider_event_id,
            "event": event_type,
            "contains": ["payment"],
            "created_at": 1766700000,
            "payload": {},
        },
        attempts=0,
        lease_token=uuid.uuid4(),
        locked_by="worker_test_1",
        lease_expires_at=now + timedelta(seconds=60),
        received_at=now,
        signature_verified=signature_verified,
    )


@pytest.mark.asyncio
async def test_bridge_staged_event_checks_signature_env_and_lease_without_reverify() -> None:
    actor_id = uuid.uuid4()
    # Unverified staged event fails closed
    with pytest.raises(RazorpayBridgeValidationError, match="unverified"):
        await bridge_staged_razorpay_event(
            AsyncMock(),
            claimed_event=_make_claimed("subscription.charged", signature_verified=False),
            actor_user_id=actor_id,
            sku_catalog=_TEST_CATALOG,
            commit=False,
        )

    # Non-test staged event fails closed
    with pytest.raises(RazorpayBridgeEnvironmentError):
        await bridge_staged_razorpay_event(
            AsyncMock(),
            claimed_event=_make_claimed("subscription.charged", environment="live"),
            actor_user_id=actor_id,
            sku_catalog=_TEST_CATALOG,
            commit=False,
        )

    # Staged event trusts signature_verified=True + validates lease without calling verify_razorpay_webhook_signature
    claimed = _make_claimed(
        "refund.processed",
        payload={
            "entity": "event",
            "account_id": "test_merchant",
            "event": "refund.processed",
            "contains": ["refund"],
            "created_at": 1766700000,
            "payload": {"refund": {"entity": {"id": "rfnd_1", "payment_id": "pay_missing"}}},
        },
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_scalar_result(None))
    with (
        patch(
            "app.services.billing.razorpay.lifecycle_bridge.verify_razorpay_webhook_signature",
            side_effect=AssertionError("Must not re-verify raw HMAC on staged event"),
        ),
        patch(
            "app.services.billing.razorpay.lifecycle_bridge.assert_valid_worker_lease",
            new=AsyncMock(),
        ) as mock_lease,
    ):
        res = await bridge_staged_razorpay_event(
            db,
            claimed_event=claimed,
            actor_user_id=actor_id,
            sku_catalog=_TEST_CATALOG,
            commit=False,
        )
    assert res.action == "deferred_unassociated_reconciliation"
    mock_lease.assert_awaited_once()


@pytest.mark.asyncio
async def test_worker_handler_registration_and_error_translation() -> None:
    actor_id = uuid.uuid4()
    dispatcher = RazorpayWebhookDispatcher()
    register_razorpay_bridge_handlers(
        dispatcher,
        sku_catalog=_TEST_CATALOG,
        actor_user_id=actor_id,
    )
    # Does not collide with agreement_handlers.py events
    for legacy_ev in (
        "subscription.authenticated",
        "subscription.activated",
        "subscription.updated",
        "subscription.completed",
    ):
        assert not dispatcher.has_handler(legacy_ev)
    for ev in BRIDGE_WORKER_EVENT_TYPES:
        assert dispatcher.has_handler(ev)

    handler = create_razorpay_bridge_worker_handler(
        sku_catalog=_TEST_CATALOG,
        actor_user_id=actor_id,
    )
    with patch(
        "app.services.billing.razorpay.lifecycle_bridge.assert_valid_worker_lease",
        new=AsyncMock(),
    ):
        with pytest.raises(RazorpayScopeMismatchError):
            await handler(_make_claimed("subscription.charged", environment="live"), AsyncMock())

        with pytest.raises(RazorpayPayloadValidationError):
            await handler(_make_claimed("subscription.charged", signature_verified=False), AsyncMock())

        db_missing = AsyncMock()
        db_missing.execute = AsyncMock(return_value=_scalar_result(None))
        with pytest.raises(RazorpayWebhookReconciliationConflictError):
            await handler(_make_claimed("payment.failed"), db_missing)
