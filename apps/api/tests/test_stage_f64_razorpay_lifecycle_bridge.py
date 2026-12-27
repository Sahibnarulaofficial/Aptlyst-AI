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
            "app.services.billing.razorpay.lifecycle_bridge.verify_trusted_bridge_actor",
            new=AsyncMock(),
        ),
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
        patch(
            "app.services.billing.razorpay.lifecycle_bridge.verify_trusted_bridge_actor",
            new=AsyncMock(),
        ) as mock_actor,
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
    mock_actor.assert_awaited_once()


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
    with (
        patch(
            "app.services.billing.razorpay.lifecycle_bridge.assert_valid_worker_lease",
            new=AsyncMock(),
        ),
        patch(
            "app.services.billing.razorpay.lifecycle_bridge.verify_trusted_bridge_actor",
            new=AsyncMock(),
        ),
    ):
        with pytest.raises(RazorpayScopeMismatchError):
            await handler(_make_claimed("subscription.charged", environment="live"), AsyncMock())

        with pytest.raises(RazorpayPayloadValidationError):
            await handler(_make_claimed("subscription.charged", signature_verified=False), AsyncMock())

        db_missing = AsyncMock()
        db_missing.execute = AsyncMock(return_value=_scalar_result(None))
        with pytest.raises(RazorpayWebhookReconciliationConflictError):
            await handler(_make_claimed("payment.failed"), db_missing)


# =============================================================================
# Stage F.6.4.4 — Centralized Worker Bootstrap & Bridge Registration Tests
# =============================================================================

_TEST_CATALOG_JSON = json.dumps(
    {
        "plans": {
            "plan_test_starter": {
                "provider_plan_id": "plan_test_starter",
                "plan_tier": "starter",
                "expected_amount_minor_units": 9900,
                "expected_currency": "INR",
            }
        },
        "addons": {
            "sku_test_pack": {
                "sku_code": "sku_test_pack",
                "sku_type": "session_pack",
                "expected_amount_minor_units": 4000,
                "expected_currency": "INR",
                "session_pack_quantity": 25,
            }
        },
    }
)


def _bridge_settings(
    *,
    enabled: bool = True,
    env: str = "development",
    rzp_env: str = "test",
    actor_id: str | None = None,
    catalog_json: str = _TEST_CATALOG_JSON,
):
    from pydantic import SecretStr

    return SimpleNamespace(
        environment=env,
        razorpay_environment=rzp_env,
        razorpay_test_bridge_enabled=enabled,
        razorpay_test_bridge_system_actor_id=(
            actor_id if actor_id is not None else str(uuid.uuid4())
        ),
        razorpay_test_bridge_sku_catalog_json=SecretStr(catalog_json),
        validate_webhook_worker_configuration=lambda: None,
    )


def _cleanup_bridge_handlers(dispatcher: RazorpayWebhookDispatcher) -> None:
    for ev in BRIDGE_WORKER_EVENT_TYPES:
        existing = dispatcher.get_handler(ev)
        if existing is not None and getattr(existing, "_is_razorpay_test_bridge_handler", False):
            dispatcher.unregister(ev)


def test_f644_catalog_and_actor_validation_fail_closed() -> None:
    from app.services.billing.razorpay.lifecycle_bridge import (
        RazorpayBridgeConfigurationError,
        load_test_mode_sku_catalog_from_json,
        resolve_bridge_system_actor_id,
    )

    with pytest.raises(RazorpayBridgeConfigurationError):
        resolve_bridge_system_actor_id("")
    with pytest.raises(RazorpayBridgeConfigurationError):
        resolve_bridge_system_actor_id("not-a-uuid")
    with pytest.raises(RazorpayBridgeConfigurationError):
        resolve_bridge_system_actor_id("00000000-0000-0000-0000-000000000000")
    valid_actor = uuid.uuid4()
    assert resolve_bridge_system_actor_id(str(valid_actor)) == valid_actor

    with pytest.raises(RazorpayBridgeConfigurationError):
        load_test_mode_sku_catalog_from_json("")
    with pytest.raises(RazorpayBridgeConfigurationError):
        load_test_mode_sku_catalog_from_json("{invalid")
    with pytest.raises(RazorpayBridgeConfigurationError):
        load_test_mode_sku_catalog_from_json("{}")
    with pytest.raises(RazorpayBridgeConfigurationError):
        load_test_mode_sku_catalog_from_json(
            json.dumps({"plans": {"p1": {"provider_plan_id": "p2", "plan_tier": "starter", "expected_amount_minor_units": 100, "expected_currency": "INR"}}})
        )
    parsed = load_test_mode_sku_catalog_from_json(_TEST_CATALOG_JSON)
    assert "plan_test_starter" in parsed.plans
    assert "sku_test_pack" in parsed.addons


def test_f644_bootstrap_disabled_live_rejected_idempotent_and_no_agreement_collision() -> None:
    from app.services.billing.razorpay import agreement_handlers as _ah  # noqa: F401
    from app.services.billing.razorpay.lifecycle_bridge import (
        AGREEMENT_OWNED_EVENT_TYPES,
        RazorpayBridgeConfigurationError,
        bootstrap_razorpay_test_bridge_handlers,
    )
    from app.services.billing.razorpay.webhook_engine import default_razorpay_dispatcher

    # Disabled: registers nothing
    d_disabled = RazorpayWebhookDispatcher()
    assert (
        bootstrap_razorpay_test_bridge_handlers(
            d_disabled,
            environment="test",
            settings_obj=_bridge_settings(enabled=False),
        )
        is False
    )
    for ev in BRIDGE_WORKER_EVENT_TYPES:
        assert not d_disabled.has_handler(ev)

    # Live worker / production deployment: strictly rejected
    d_live = RazorpayWebhookDispatcher()
    with pytest.raises(RazorpayBridgeEnvironmentError):
        bootstrap_razorpay_test_bridge_handlers(
            d_live,
            environment="live",
            settings_obj=_bridge_settings(enabled=True, env="development", rzp_env="live"),
        )
    with pytest.raises(RazorpayBridgeEnvironmentError):
        bootstrap_razorpay_test_bridge_handlers(
            d_live,
            environment="test",
            settings_obj=_bridge_settings(enabled=True, env="production", rzp_env="live"),
        )

    # Cannot override agreement-owned event types
    with pytest.raises(RazorpayBridgeConfigurationError):
        register_razorpay_bridge_handlers(
            RazorpayWebhookDispatcher(),
            sku_catalog=_TEST_CATALOG,
            actor_user_id=uuid.uuid4(),
            event_types=("subscription.activated",),
        )

    # Idempotent registration preserves agreement handlers
    before_agreements = {
        ev: default_razorpay_dispatcher.get_handler(ev) for ev in AGREEMENT_OWNED_EVENT_TYPES
    }
    try:
        cfg = _bridge_settings(enabled=True)
        assert bootstrap_razorpay_test_bridge_handlers(
            default_razorpay_dispatcher, environment="test", settings_obj=cfg
        ) is True
        first_handler = default_razorpay_dispatcher.get_handler("subscription.charged")
        assert first_handler is not None
        assert bootstrap_razorpay_test_bridge_handlers(
            default_razorpay_dispatcher, environment="test", settings_obj=cfg
        ) is True
        assert default_razorpay_dispatcher.get_handler("subscription.charged") is first_handler
        for ev, orig in before_agreements.items():
            assert orig is not None
            assert default_razorpay_dispatcher.get_handler(ev) is orig
    finally:
        _cleanup_bridge_handlers(default_razorpay_dispatcher)


@pytest.mark.asyncio
async def test_f644_run_worker_and_cli_use_bootstrap_and_respect_custom_dispatcher() -> None:
    from app.services.billing.razorpay.lifecycle_bridge import AGREEMENT_OWNED_EVENT_TYPES
    from app.services.billing.razorpay.webhook_engine import default_razorpay_dispatcher
    from app.workers import razorpay_webhook_worker as rww

    _cleanup_bridge_handlers(default_razorpay_dispatcher)
    fake_worker_instance = MagicMock()
    fake_worker_instance.run_once = AsyncMock(return_value=0)
    fake_worker_instance.worker_id = "w_test"

    try:
        # 1. Normal run_worker() with bridge enabled registers handlers on default dispatcher
        cfg_on = _bridge_settings(enabled=True)
        with (
            patch("app.services.billing.razorpay.lifecycle_bridge.settings", cfg_on),
            patch.object(rww, "settings", cfg_on),
            patch.object(rww, "setup_signal_handlers"),
            patch.object(rww, "RazorpayWebhookWorker", return_value=fake_worker_instance) as mock_cls,
        ):
            rc = await rww.run_worker(
                run_once_only=True,
                session_factory=lambda: AsyncMock(),
                environment="test",
                merchant_account_id="test_merchant",
            )
            assert rc == 0
            used_dispatcher = mock_cls.call_args.kwargs["dispatcher"]
            assert used_dispatcher is default_razorpay_dispatcher
            for ev in BRIDGE_WORKER_EVENT_TYPES:
                assert used_dispatcher.has_handler(ev)
            for ag_ev in AGREEMENT_OWNED_EVENT_TYPES:
                assert used_dispatcher.has_handler(ag_ev)

        # 2. Custom dispatcher injection is NOT mutated by bootstrap
        custom_dispatcher = RazorpayWebhookDispatcher()
        with (
            patch("app.services.billing.razorpay.lifecycle_bridge.settings", cfg_on),
            patch.object(rww, "settings", cfg_on),
            patch.object(rww, "setup_signal_handlers"),
            patch.object(rww, "RazorpayWebhookWorker", return_value=fake_worker_instance) as mock_cls,
        ):
            await rww.run_worker(
                run_once_only=True,
                session_factory=lambda: AsyncMock(),
                dispatcher=custom_dispatcher,
                environment="test",
                merchant_account_id="test_merchant",
            )
            assert mock_cls.call_args.kwargs["dispatcher"] is custom_dispatcher
            for ev in BRIDGE_WORKER_EVENT_TYPES:
                assert not custom_dispatcher.has_handler(ev)

    finally:
        _cleanup_bridge_handlers(default_razorpay_dispatcher)


def test_f644_cli_main_routes_through_run_worker() -> None:
    from app.workers import razorpay_webhook_worker as rww

    with (
        patch.object(rww, "run_worker", new=AsyncMock(return_value=0)) as mock_run_worker,
        pytest.raises(SystemExit) as exc_info,
    ):
        rww.main(["--once"])
    assert exc_info.value.code == 0
    mock_run_worker.assert_awaited_once()
    assert mock_run_worker.await_args.kwargs["run_once_only"] is True


# =============================================================================
# Stage F.6.4.4.1 — Trusted System Actor & ISO 4217 Currency Validation Tests
# =============================================================================


@pytest.mark.asyncio
async def test_f6441_trusted_actor_rejects_org_member_and_bad_context() -> None:
    from app.services.billing.razorpay.lifecycle_bridge import (
        RazorpayBridgeActorAuthorizationError,
        TrustedBillingBridgeActor,
        verify_trusted_bridge_actor,
    )

    actor_id = uuid.uuid4()
    # Nil UUID rejected
    with pytest.raises(RazorpayBridgeActorAuthorizationError):
        TrustedBillingBridgeActor(actor_user_id=uuid.UUID(int=0))

    # Wrong source / role rejected
    with pytest.raises(RazorpayBridgeActorAuthorizationError):
        TrustedBillingBridgeActor(actor_user_id=actor_id, source="membership_verified")  # type: ignore[arg-type]
    with pytest.raises(RazorpayBridgeActorAuthorizationError):
        TrustedBillingBridgeActor(actor_user_id=actor_id, designated_role="admin")  # type: ignore[arg-type]

    # Missing / random non-member UUID not in system_billing_principals rejected
    db_missing = AsyncMock()
    db_missing.execute = AsyncMock(return_value=_scalar_result(None))
    with pytest.raises(RazorpayBridgeActorAuthorizationError, match="not registered"):
        await verify_trusted_bridge_actor(db_missing, actor_id)

    def _principal(
        *,
        status: str = "active",
        revoked_at=None,
        principal_type: str = "razorpay_test_bridge_worker",
        designated_role: str = "razorpay_test_bridge_worker",
        environment: str = "test",
    ):
        return SimpleNamespace(
            id=actor_id,
            status=status,
            revoked_at=revoked_at,
            principal_type=principal_type,
            designated_role=designated_role,
            environment=environment,
        )

    # Revoked principal rejected
    db_revoked = AsyncMock()
    db_revoked.execute = AsyncMock(
        return_value=_scalar_result(_principal(status="revoked", revoked_at=object()))
    )
    with pytest.raises(RazorpayBridgeActorAuthorizationError, match="revoked"):
        await verify_trusted_bridge_actor(db_revoked, actor_id)

    # Wrong role rejected
    db_role = AsyncMock()
    db_role.execute = AsyncMock(
        return_value=_scalar_result(
            _principal(
                principal_type="billing_lifecycle_worker",
                designated_role="billing_lifecycle_worker",
            )
        )
    )
    with pytest.raises(RazorpayBridgeActorAuthorizationError, match="unauthorized role"):
        await verify_trusted_bridge_actor(db_role, actor_id)

    # Wrong environment rejected
    db_env = AsyncMock()
    db_env.execute = AsyncMock(return_value=_scalar_result(_principal(environment="live")))
    with pytest.raises(RazorpayBridgeActorAuthorizationError, match="environment"):
        await verify_trusted_bridge_actor(db_env, actor_id)

    # Ordinary organization member rejected even if principal row existed
    db_member = AsyncMock()
    db_member.execute = AsyncMock(
        side_effect=[_scalar_result(_principal()), _scalar_result(actor_id)]
    )
    with pytest.raises(RazorpayBridgeActorAuthorizationError, match="ordinary organization member"):
        await verify_trusted_bridge_actor(db_member, actor_id)

    # Valid active persisted test-mode system principal accepted
    db_system = AsyncMock()
    db_system.execute = AsyncMock(
        side_effect=[_scalar_result(_principal()), _scalar_result(None)]
    )
    verified = await verify_trusted_bridge_actor(db_system, actor_id)
    assert verified.actor_user_id == actor_id
    assert verified.source == "system_billing"
    assert verified.designated_role == "razorpay_test_bridge_worker"


@pytest.mark.asyncio
async def test_f6441_worker_handler_quarantines_unauthorized_org_member_actor() -> None:
    from app.services.billing.razorpay.lifecycle_bridge import (
        create_razorpay_bridge_worker_handler,
    )

    org_member_actor = uuid.uuid4()
    handler = create_razorpay_bridge_worker_handler(
        sku_catalog=_TEST_CATALOG,
        actor_user_id=org_member_actor,
    )
    principal = SimpleNamespace(
        id=org_member_actor,
        status="active",
        revoked_at=None,
        principal_type="razorpay_test_bridge_worker",
        designated_role="razorpay_test_bridge_worker",
        environment="test",
    )
    db_member = AsyncMock()
    db_member.execute = AsyncMock(
        side_effect=[_scalar_result(principal), _scalar_result(org_member_actor)]
    )
    with patch(
        "app.services.billing.razorpay.lifecycle_bridge.assert_valid_worker_lease",
        new=AsyncMock(),
    ):
        with pytest.raises(RazorpayScopeMismatchError, match="ordinary organization member"):
            await handler(_make_claimed("payment.failed"), db_member)


def test_f6441_iso_4217_currency_validation() -> None:
    from app.services.billing.razorpay.lifecycle_bridge import (
        RazorpayBridgeConfigurationError,
        load_test_mode_sku_catalog_from_json,
    )

    for fake_currency in ("ZZZ", "FOO", "XXX", "BTC", "US", "123"):
        bad_json = json.dumps(
            {
                "plans": {
                    "plan_bad": {
                        "provider_plan_id": "plan_bad",
                        "plan_tier": "starter",
                        "expected_amount_minor_units": 9900,
                        "expected_currency": fake_currency,
                    }
                }
            }
        )
        with pytest.raises(RazorpayBridgeConfigurationError, match="supported test-catalog currency set"):
            load_test_mode_sku_catalog_from_json(bad_json)

    for real_currency in ("INR", "USD", "EUR"):
        ok_json = json.dumps(
            {
                "plans": {
                    "plan_ok": {
                        "provider_plan_id": "plan_ok",
                        "plan_tier": "starter",
                        "expected_amount_minor_units": 9900,
                        "expected_currency": real_currency,
                    }
                }
            }
        )
        parsed = load_test_mode_sku_catalog_from_json(ok_json)
        assert parsed.plans["plan_ok"].expected_currency == real_currency
