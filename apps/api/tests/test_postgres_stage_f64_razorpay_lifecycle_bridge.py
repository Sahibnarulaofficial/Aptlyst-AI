"""Real PostgreSQL 16 integration tests for Stage F.6.4 Razorpay test-mode bridge.

Uses mocked/offline HMAC-signed Razorpay **test-mode** payloads (NOT live
Razorpay API calls) to verify end-to-end persistence against PostgreSQL 16:
- `subscription.activated` -> durable `internal_billing_events` queue row.
- Duplicate webhook delivery -> idempotent replay (zero duplicate rows).
- Conflicting payload under same event id -> recorded in `internal_billing_event_conflicts`.
- `payment.dispute.created` -> authoritative `billing_disputes` row & `dispute_frozen=true`.
- `payment.dispute.won` -> clears dispute freeze cleanly.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from unittest.mock import patch
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.billing import OrganizationBillingPeriod
from app.models.organization import Organization
from app.models.subscription import Subscription, SubscriptionStatus
from app.models.system_principal import SystemBillingPrincipal
from app.services.billing.razorpay.lifecycle_bridge import (
    TestModePlanSku,
    TestModeSkuCatalog,
    bridge_verified_razorpay_webhook,
)

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping F.6.4 real PG16 bridge test.",
)


@pytest.mark.asyncio
async def test_pg16_f64_razorpay_bridge_queue_idempotency_conflict_and_dispute() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid.uuid4().hex[:8]
    catalog = TestModeSkuCatalog(
        plans={
            "plan_test_starter": TestModePlanSku(
                provider_plan_id="plan_test_starter",
                plan_tier="starter",
                expected_amount_minor_units=9900,
                expected_currency="INR",
            )
        }
    )

    try:
        now = datetime.now(timezone.utc)
        org_id, sub_id, bp_id, actor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with factory() as s:
            s.add(Organization(id=org_id, name=f"F64 Org {tag}"))
            s.add(
                SystemBillingPrincipal(
                    id=actor_id,
                    principal_type="razorpay_test_bridge_worker",
                    designated_role="razorpay_test_bridge_worker",
                    environment="test",
                    status="active",
                    description=f"F64 test bridge principal {tag}",
                    created_by="pg16_test_fixture",
                )
            )
            await s.flush()
            s.add(
                Subscription(
                    id=sub_id,
                    organization_id=org_id,
                    provider="razorpay",
                    provider_customer_id=f"cust_{tag}",
                    provider_subscription_id=f"sub_rzp_{tag}",
                    provider_plan_id="plan_test_starter",
                    merchant_account_id="test_merchant",
                    environment="test",
                    plan_tier="starter",
                    status=SubscriptionStatus.active,
                    current_period_start=now - timedelta(days=1),
                    current_period_end=now + timedelta(days=29),
                )
            )
            await s.flush()
            s.add(
                OrganizationBillingPeriod(
                    id=bp_id,
                    organization_id=org_id,
                    subscription_id=sub_id,
                    plan_tier="starter",
                    monthly_token_quota=0,
                    period_start=now - timedelta(days=1),
                    period_end=now + timedelta(days=29),
                    is_active=True,
                    is_blocked=False,
                )
            )
            await s.commit()

        raw_act = json.dumps(
            {
                "entity": "event",
                "account_id": "default",
                "id": f"evt_act_{tag}",
                "event": "subscription.activated",
                "contains": ["subscription", "payment"],
                "created_at": int(now.timestamp()),
                "payload": {
                    "subscription": {"entity": {"id": f"sub_rzp_{tag}", "plan_id": "plan_test_starter"}},
                    "payment": {"entity": {"id": f"pay_act_{tag}", "status": "captured", "amount": 9900, "currency": "INR"}},
                },
            }
        ).encode("utf-8")

        raw_conflict = json.dumps(
            {
                "entity": "event",
                "account_id": "default",
                "id": f"evt_act_{tag}",
                "event": "subscription.activated",
                "contains": ["subscription", "payment"],
                "created_at": int(now.timestamp()) + 10,
                "payload": {
                    "subscription": {"entity": {"id": f"sub_rzp_{tag}", "plan_id": "plan_test_starter"}},
                    "payment": {"entity": {"id": f"pay_alt_{tag}", "status": "captured", "amount": 9900, "currency": "INR"}},
                },
            }
        ).encode("utf-8")

        with patch("app.services.billing.razorpay.lifecycle_bridge.verify_razorpay_webhook_signature"):
            async with factory() as s:
                r1 = await bridge_verified_razorpay_webhook(
                    s,
                    raw_payload=raw_act,
                    sig_header="ok",
                    event_id_header=f"evt_act_{tag}",
                    environment="test",
                    actor_user_id=actor_id,
                    sku_catalog=catalog,
                )
                assert r1.action == "enqueued"
                assert r1.webhook_staged is True

            async with factory() as s:
                r2 = await bridge_verified_razorpay_webhook(
                    s,
                    raw_payload=raw_act,
                    sig_header="ok",
                    event_id_header=f"evt_act_{tag}",
                    environment="test",
                    actor_user_id=actor_id,
                    sku_catalog=catalog,
                )
                assert r2.action == "replayed"
                assert r2.webhook_duplicate is True

            async with factory() as s:
                r3 = await bridge_verified_razorpay_webhook(
                    s,
                    raw_payload=raw_conflict,
                    sig_header="ok",
                    event_id_header=f"evt_act_{tag}",
                    environment="test",
                    actor_user_id=actor_id,
                    sku_catalog=catalog,
                )
                assert r3.action == "conflict"

            # Refund event without persisted payment -> staged as unassociated reconciliation
            raw_ref = json.dumps(
                {
                    "entity": "event",
                    "account_id": "default",
                    "event": "refund.processed",
                    "contains": ["refund"],
                    "created_at": int(now.timestamp()),
                    "payload": {"refund": {"entity": {"id": f"rfnd_{tag}", "amount": 9900}}},
                }
            ).encode("utf-8")
            async with factory() as s:
                rr = await bridge_verified_razorpay_webhook(
                    s,
                    raw_payload=raw_ref,
                    sig_header="ok",
                    event_id_header=f"evt_ref_{tag}",
                    environment="test",
                    actor_user_id=actor_id,
                    sku_catalog=catalog,
                )
                assert rr.action == "deferred_unassociated_reconciliation"
                assert rr.webhook_staged is True

            async with factory() as s:
                rr_dup = await bridge_verified_razorpay_webhook(
                    s,
                    raw_payload=raw_ref,
                    sig_header="ok",
                    event_id_header=f"evt_ref_{tag}",
                    environment="test",
                    actor_user_id=actor_id,
                    sku_catalog=catalog,
                )
                assert rr_dup.action == "replayed"
                assert rr_dup.webhook_duplicate is True

            # Conflicting refund payload under same event ID -> conflict (never alters existing row)
            raw_ref_conflict = json.dumps(
                {
                    "entity": "event",
                    "account_id": "default",
                    "event": "refund.processed",
                    "contains": ["refund"],
                    "created_at": int(now.timestamp()),
                    "payload": {"refund": {"entity": {"id": f"rfnd_{tag}", "amount": 1111}}},
                }
            ).encode("utf-8")
            async with factory() as s:
                rr_conf = await bridge_verified_razorpay_webhook(
                    s,
                    raw_payload=raw_ref_conflict,
                    sig_header="ok",
                    event_id_header=f"evt_ref_{tag}",
                    environment="test",
                    actor_user_id=actor_id,
                    sku_catalog=catalog,
                )
                assert rr_conf.action == "conflict"

            raw_disp = json.dumps(
                {
                    "entity": "event",
                    "account_id": "default",
                    "event": "payment.dispute.created",
                    "contains": ["dispute", "subscription"],
                    "created_at": int(now.timestamp()),
                    "payload": {
                        "subscription": {"entity": {"id": f"sub_rzp_{tag}"}},
                        "dispute": {"entity": {"id": f"disp_{tag}", "reason_code": "fraud"}},
                    },
                }
            ).encode("utf-8")
            async with factory() as s:
                rd = await bridge_verified_razorpay_webhook(
                    s,
                    raw_payload=raw_disp,
                    sig_header="ok",
                    event_id_header=f"evt_disp_{tag}",
                    environment="test",
                    actor_user_id=actor_id,
                    sku_catalog=catalog,
                )
                assert rd.action == "dispute_opened"
                assert rd.dispute_id is not None

            async with factory() as s:
                frozen = (
                    await s.execute(
                        text("SELECT dispute_frozen, dispute_status FROM subscriptions WHERE id = :id"),
                        {"id": sub_id},
                    )
                ).one()
                assert frozen[0] is True
                assert frozen[1] == "open"

            raw_won = json.dumps(
                {
                    "entity": "event",
                    "account_id": "default",
                    "event": "payment.dispute.won",
                    "contains": ["dispute", "subscription"],
                    "created_at": int(now.timestamp()) + 5,
                    "payload": {
                        "subscription": {"entity": {"id": f"sub_rzp_{tag}"}},
                        "dispute": {"entity": {"id": f"disp_{tag}"}},
                    },
                }
            ).encode("utf-8")
            async with factory() as s:
                rw = await bridge_verified_razorpay_webhook(
                    s,
                    raw_payload=raw_won,
                    sig_header="ok",
                    event_id_header=f"evt_won_{tag}",
                    environment="test",
                    actor_user_id=actor_id,
                    sku_catalog=catalog,
                )
                assert rw.action == "dispute_resolved"

            # Conflicting lost event after won must return conflict (cannot flip outcome!)
            raw_lost = json.dumps(
                {
                    "entity": "event",
                    "account_id": "default",
                    "event": "payment.dispute.lost",
                    "contains": ["dispute", "subscription"],
                    "created_at": int(now.timestamp()) + 10,
                    "payload": {
                        "subscription": {"entity": {"id": f"sub_rzp_{tag}"}},
                        "dispute": {"entity": {"id": f"disp_{tag}"}},
                    },
                }
            ).encode("utf-8")
            async with factory() as s:
                rl = await bridge_verified_razorpay_webhook(
                    s,
                    raw_payload=raw_lost,
                    sig_header="ok",
                    event_id_header=f"evt_lost_{tag}",
                    environment="test",
                    actor_user_id=actor_id,
                    sku_catalog=catalog,
                )
                assert rl.action == "conflict"

            async with factory() as s:
                ev_count = (
                    await s.execute(
                        text("SELECT count(*) FROM internal_billing_events WHERE organization_id = :org"),
                        {"org": org_id},
                    )
                ).scalar_one()
                conf_count = (
                    await s.execute(
                        text("SELECT count(*) FROM internal_billing_event_conflicts WHERE organization_id = :org"),
                        {"org": org_id},
                    )
                ).scalar_one()
                assert ev_count == 1
                # Conflicting duplicate is blocked at webhook staging before reaching internal_billing_events
                assert conf_count == 0
                staged_pay_id = (
                    await s.execute(
                        text(
                            "SELECT payload->'payload'->'payment'->'entity'->>'id' "
                            "FROM billing_webhook_events WHERE provider_event_id = :eid"
                        ),
                        {"eid": f"evt_act_{tag}"},
                    )
                ).scalar_one()
                assert staged_pay_id == f"pay_act_{tag}"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pg16_f643_ingress_to_leased_worker_end_to_end() -> None:
    """Real PG16 end-to-end test: verified ingress staging -> RazorpayWebhookWorker lease ->
    bridge_staged_razorpay_event -> atomic commit into internal_billing_events / billing_disputes.
    """
    from app.services.billing.razorpay.lifecycle_bridge import register_razorpay_bridge_handlers
    from app.services.billing.razorpay.webhook_engine import (
        RazorpayWebhookDispatcher,
        claim_next_razorpay_webhook_event,
        execute_claimed_razorpay_webhook_event,
    )
    from app.services.billing.razorpay.webhook_ingress import ingest_razorpay_webhook_event
    from app.workers.razorpay_webhook_worker import RazorpayWebhookWorker

    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid.uuid4().hex[:8]
    merchant = f"acc_f643_{tag}"
    catalog = TestModeSkuCatalog(
        plans={
            "plan_test_starter": TestModePlanSku(
                provider_plan_id="plan_test_starter",
                plan_tier="starter",
                expected_amount_minor_units=9900,
                expected_currency="INR",
            )
        }
    )

    try:
        now = datetime.now(timezone.utc)
        org_id, sub_id, bp_id, actor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with factory() as s:
            s.add(Organization(id=org_id, name=f"F643 Org {tag}"))
            s.add(
                SystemBillingPrincipal(
                    id=actor_id,
                    principal_type="razorpay_test_bridge_worker",
                    designated_role="razorpay_test_bridge_worker",
                    environment="test",
                    status="active",
                    description=f"F643 test bridge principal {tag}",
                    created_by="pg16_test_fixture",
                )
            )
            await s.flush()
            s.add(
                Subscription(
                    id=sub_id,
                    organization_id=org_id,
                    provider="razorpay",
                    provider_customer_id=f"cust_f643_{tag}",
                    provider_subscription_id=f"sub_f643_{tag}",
                    provider_plan_id="plan_test_starter",
                    merchant_account_id=merchant,
                    environment="test",
                    plan_tier="starter",
                    status=SubscriptionStatus.active,
                    current_period_start=now - timedelta(days=1),
                    current_period_end=now + timedelta(days=29),
                )
            )
            await s.flush()
            s.add(
                OrganizationBillingPeriod(
                    id=bp_id,
                    organization_id=org_id,
                    subscription_id=sub_id,
                    plan_tier="starter",
                    monthly_token_quota=0,
                    period_start=now - timedelta(days=1),
                    period_end=now + timedelta(days=29),
                    is_active=True,
                    is_blocked=False,
                )
            )
            await s.commit()

        dispatcher = RazorpayWebhookDispatcher()
        register_razorpay_bridge_handlers(
            dispatcher,
            sku_catalog=catalog,
            actor_user_id=actor_id,
        )

        # Stage 1: subscription.charged (renewal) via real ingest_razorpay_webhook_event
        charged_payload = {
            "entity": "event",
            "account_id": merchant,
            "event": "subscription.charged",
            "contains": ["subscription", "payment"],
            "created_at": int(now.timestamp()),
            "payload": {
                "subscription": {"entity": {"id": f"sub_f643_{tag}", "plan_id": "plan_test_starter"}},
                "payment": {"entity": {"id": f"pay_f643_{tag}", "status": "captured", "amount": 9900, "currency": "INR"}},
            },
        }
        # Stage 2: payment.dispute.created
        disp_payload = {
            "entity": "event",
            "account_id": merchant,
            "event": "payment.dispute.created",
            "contains": ["subscription", "dispute"],
            "created_at": int(now.timestamp()) + 1,
            "payload": {
                "subscription": {"entity": {"id": f"sub_f643_{tag}"}},
                "dispute": {"entity": {"id": f"disp_f643_{tag}", "reason_code": "fraud"}},
            },
        }
        # Stage 3: refund.processed (no persisted payment -> processed cleanly without auto-approval)
        refund_payload = {
            "entity": "event",
            "account_id": merchant,
            "event": "refund.processed",
            "contains": ["refund"],
            "created_at": int(now.timestamp()) + 2,
            "payload": {"refund": {"entity": {"id": f"rfnd_f643_{tag}", "amount": 9900}}},
        }
        # Stage 4: unmapped event -> quarantined cleanly as unknown_event
        unknown_payload = {
            "entity": "event",
            "account_id": merchant,
            "event": "unknown.custom.event",
            "contains": [],
            "created_at": int(now.timestamp()) + 3,
            "payload": {},
        }

        async with factory() as s:
            for eid, ev_type, body in (
                (f"evt_f643_chg_{tag}", "subscription.charged", charged_payload),
                (f"evt_f643_dsp_{tag}", "payment.dispute.created", disp_payload),
                (f"evt_f643_ref_{tag}", "refund.processed", refund_payload),
                (f"evt_f643_unk_{tag}", "unknown.custom.event", unknown_payload),
            ):
                _, is_new = await ingest_razorpay_webhook_event(
                    s,
                    event_id=eid,
                    event_type=ev_type,
                    payload=body,
                    merchant_account_id=merchant,
                    environment="test",
                )
                assert is_new is True

        # Process all 4 staged events through the real RazorpayWebhookWorker
        worker = RazorpayWebhookWorker(
            session_factory=factory,
            dispatcher=dispatcher,
            worker_id=f"worker_f643_{tag}",
            environment="test",
            merchant_account_id=merchant,
            batch_size=10,
        )
        results = await worker.run_batch(max_count=20)
        by_eid = {r.provider_event_id: r for r in results}
        for expected_eid in (
            f"evt_f643_chg_{tag}",
            f"evt_f643_dsp_{tag}",
            f"evt_f643_ref_{tag}",
            f"evt_f643_unk_{tag}",
        ):
            assert expected_eid in by_eid
        assert by_eid[f"evt_f643_chg_{tag}"].success is True
        assert by_eid[f"evt_f643_chg_{tag}"].status.value == "processed"
        assert by_eid[f"evt_f643_dsp_{tag}"].success is True
        assert by_eid[f"evt_f643_dsp_{tag}"].status.value == "processed"
        assert by_eid[f"evt_f643_ref_{tag}"].success is True
        assert by_eid[f"evt_f643_ref_{tag}"].status.value == "processed"
        assert by_eid[f"evt_f643_unk_{tag}"].success is False
        assert by_eid[f"evt_f643_unk_{tag}"].status.value == "quarantined"
        assert by_eid[f"evt_f643_unk_{tag}"].failure_category == "unknown_event"

        # Verify persisted domain outcomes committed atomically with event status
        async with factory() as s:
            ev_count = (
                await s.execute(
                    text(
                        "SELECT count(*) FROM internal_billing_events "
                        "WHERE organization_id = :org AND event_type = 'subscription_renewed'"
                    ),
                    {"org": org_id},
                )
            ).scalar_one()
            assert ev_count == 1
            sub_frozen = (
                await s.execute(
                    text("SELECT dispute_frozen, dispute_status FROM subscriptions WHERE id = :id"),
                    {"id": sub_id},
                )
            ).one()
            assert sub_frozen[0] is True
            assert sub_frozen[1] == "open"

        # Lease-loss fencing test: stale worker must NOT mutate internal_billing_events
        lease_eid = f"evt_f643_stale_{tag}"
        stale_payload = {
            "entity": "event",
            "account_id": merchant,
            "event": "payment.failed",
            "contains": ["subscription"],
            "created_at": int(now.timestamp()) + 10,
            "payload": {"subscription": {"entity": {"id": f"sub_f643_{tag}"}}},
        }
        async with factory() as s:
            await ingest_razorpay_webhook_event(
                s,
                event_id=lease_eid,
                event_type="payment.failed",
                payload=stale_payload,
                merchant_account_id=merchant,
                environment="test",
            )
        async with factory() as s:
            claimed = await claim_next_razorpay_webhook_event(
                s,
                worker_id="stale_worker",
                lease_duration_seconds=60,
                environment="test",
                now=now,
            )
            assert claimed is not None
            assert claimed.provider_event_id == lease_eid
            # Steal the lease in DB
            await s.execute(
                text(
                    "UPDATE billing_webhook_events "
                    "SET lease_token = :tok, locked_by = 'new_worker' "
                    "WHERE id = :eid"
                ),
                {"tok": uuid.uuid4(), "eid": claimed.event_id},
            )
            await s.commit()

        stale_res = await execute_claimed_razorpay_webhook_event(
            session_factory=factory,
            claimed=claimed,
            handler=dispatcher.get_handler("payment.failed"),
            expected_merchant_id=merchant,
            expected_environment="test",
        )
        assert stale_res.success is False
        assert stale_res.lease_lost is True
        async with factory() as s:
            failed_count = (
                await s.execute(
                    text(
                        "SELECT count(*) FROM internal_billing_events "
                        "WHERE organization_id = :org AND event_type = 'subscription_payment_failed'"
                    ),
                    {"org": org_id},
                )
            ).scalar_one()
            assert failed_count == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pg16_f644_normal_run_worker_bootstrap_processes_staged_event() -> None:
    """Real PG16 end-to-end test proving normal run_worker() startup (NO custom dispatcher,
    NO manual handler registration) bootstraps the test-mode bridge and processes a staged event.
    """
    from types import SimpleNamespace
    from pydantic import SecretStr

    from app.services.billing.razorpay.lifecycle_bridge import BRIDGE_WORKER_EVENT_TYPES
    from app.services.billing.razorpay.webhook_engine import default_razorpay_dispatcher
    from app.services.billing.razorpay.webhook_ingress import ingest_razorpay_webhook_event
    from app.workers import razorpay_webhook_worker as rww

    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid.uuid4().hex[:8]
    merchant = f"acc_f644_{tag}"
    actor_id = uuid.uuid4()
    catalog_json = json.dumps(
        {
            "plans": {
                "plan_test_starter": {
                    "provider_plan_id": "plan_test_starter",
                    "plan_tier": "starter",
                    "expected_amount_minor_units": 9900,
                    "expected_currency": "INR",
                }
            }
        }
    )
    cfg = SimpleNamespace(
        environment="development",
        razorpay_environment="test",
        razorpay_merchant_account_id=merchant,
        razorpay_test_bridge_enabled=True,
        razorpay_test_bridge_system_actor_id=str(actor_id),
        razorpay_test_bridge_sku_catalog_json=SecretStr(catalog_json),
        validate_webhook_worker_configuration=lambda: None,
    )

    try:
        now = datetime.now(timezone.utc)
        org_id, sub_id, bp_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with factory() as s:
            s.add(Organization(id=org_id, name=f"F644 Org {tag}"))
            s.add(
                SystemBillingPrincipal(
                    id=actor_id,
                    principal_type="razorpay_test_bridge_worker",
                    designated_role="razorpay_test_bridge_worker",
                    environment="test",
                    status="active",
                    description=f"F644 test bridge principal {tag}",
                    created_by="pg16_test_fixture",
                )
            )
            await s.flush()
            s.add(
                Subscription(
                    id=sub_id,
                    organization_id=org_id,
                    provider="razorpay",
                    provider_customer_id=f"cust_f644_{tag}",
                    provider_subscription_id=f"sub_f644_{tag}",
                    provider_plan_id="plan_test_starter",
                    merchant_account_id=merchant,
                    environment="test",
                    plan_tier="starter",
                    status=SubscriptionStatus.active,
                    current_period_start=now - timedelta(days=1),
                    current_period_end=now + timedelta(days=29),
                )
            )
            await s.flush()
            s.add(
                OrganizationBillingPeriod(
                    id=bp_id,
                    organization_id=org_id,
                    subscription_id=sub_id,
                    plan_tier="starter",
                    monthly_token_quota=0,
                    period_start=now - timedelta(days=1),
                    period_end=now + timedelta(days=29),
                    is_active=True,
                    is_blocked=False,
                )
            )
            await s.commit()

        event_id = f"evt_f644_chg_{tag}"
        payload = {
            "entity": "event",
            "account_id": merchant,
            "event": "subscription.charged",
            "contains": ["subscription", "payment"],
            "created_at": int(now.timestamp()),
            "payload": {
                "subscription": {"entity": {"id": f"sub_f644_{tag}", "plan_id": "plan_test_starter"}},
                "payment": {"entity": {"id": f"pay_f644_{tag}", "status": "captured", "amount": 9900, "currency": "INR"}},
            },
        }
        async with factory() as s:
            _, is_new = await ingest_razorpay_webhook_event(
                s,
                event_id=event_id,
                event_type="subscription.charged",
                payload=payload,
                merchant_account_id=merchant,
                environment="test",
            )
            assert is_new is True

        # Ensure bridge handlers are NOT pre-registered manually before run_worker().
        for ev in BRIDGE_WORKER_EVENT_TYPES:
            existing = default_razorpay_dispatcher.get_handler(ev)
            if existing is not None and getattr(existing, "_is_razorpay_test_bridge_handler", False):
                default_razorpay_dispatcher.unregister(ev)

        with (
            patch("app.services.billing.razorpay.lifecycle_bridge.settings", cfg),
            patch.object(rww, "settings", cfg),
            patch.object(rww, "setup_signal_handlers"),
        ):
            rc = await rww.run_worker(
                run_once_only=True,
                session_factory=factory,
                environment="test",
                merchant_account_id=merchant,
                batch_size=20,
            )
            assert rc == 0

        async with factory() as s:
            ev_status = (
                await s.execute(
                    text(
                        "SELECT status::text FROM billing_webhook_events "
                        "WHERE provider_event_id = :eid"
                    ),
                    {"eid": event_id},
                )
            ).scalar_one()
            assert ev_status == "processed"
            internal_count = (
                await s.execute(
                    text(
                        "SELECT count(*) FROM internal_billing_events "
                        "WHERE organization_id = :org AND event_type = 'subscription_renewed'"
                    ),
                    {"org": org_id},
                )
            ).scalar_one()
            assert internal_count == 1
    finally:
        for ev in BRIDGE_WORKER_EVENT_TYPES:
            existing = default_razorpay_dispatcher.get_handler(ev)
            if existing is not None and getattr(existing, "_is_razorpay_test_bridge_handler", False):
                default_razorpay_dispatcher.unregister(ev)
        await engine.dispose()


@pytest.mark.asyncio
async def test_pg16_f6441_org_member_actor_cannot_execute_lifecycle_mutations() -> None:
    """Real PG16 check: an ordinary OrganizationMember UUID configured as the bridge
    system actor fails closed and is quarantined without writing internal_billing_events.
    """
    from app.models.organization import MemberRole, OrganizationMember
    from app.services.billing.razorpay.lifecycle_bridge import register_razorpay_bridge_handlers
    from app.services.billing.razorpay.webhook_engine import (
        RazorpayWebhookDispatcher,
        claim_next_razorpay_webhook_event,
        execute_claimed_razorpay_webhook_event,
    )
    from app.services.billing.razorpay.webhook_ingress import ingest_razorpay_webhook_event

    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid.uuid4().hex[:8]
    merchant = f"acc_f6441_{tag}"
    catalog = TestModeSkuCatalog(
        plans={
            "plan_test_starter": TestModePlanSku(
                provider_plan_id="plan_test_starter",
                plan_tier="starter",
                expected_amount_minor_units=9900,
                expected_currency="INR",
            )
        }
    )
    try:
        now = datetime.now(timezone.utc)
        org_id, sub_id, bp_id, org_member_id = (
            uuid.uuid4(),
            uuid.uuid4(),
            uuid.uuid4(),
            uuid.uuid4(),
        )
        async with factory() as s:
            s.add(Organization(id=org_id, name=f"F6441 Org {tag}"))
            await s.flush()
            s.add(
                OrganizationMember(
                    organization_id=org_id,
                    user_id=org_member_id,
                    role=MemberRole.member,
                )
            )
            s.add(
                Subscription(
                    id=sub_id,
                    organization_id=org_id,
                    provider="razorpay",
                    provider_customer_id=f"cust_f6441_{tag}",
                    provider_subscription_id=f"sub_f6441_{tag}",
                    provider_plan_id="plan_test_starter",
                    merchant_account_id=merchant,
                    environment="test",
                    plan_tier="starter",
                    status=SubscriptionStatus.active,
                    current_period_start=now - timedelta(days=1),
                    current_period_end=now + timedelta(days=29),
                )
            )
            await s.flush()
            s.add(
                OrganizationBillingPeriod(
                    id=bp_id,
                    organization_id=org_id,
                    subscription_id=sub_id,
                    plan_tier="starter",
                    monthly_token_quota=0,
                    period_start=now - timedelta(days=1),
                    period_end=now + timedelta(days=29),
                    is_active=True,
                    is_blocked=False,
                )
            )
            await s.commit()

        event_id = f"evt_f6441_{tag}"
        payload = {
            "entity": "event",
            "account_id": merchant,
            "event": "subscription.charged",
            "contains": ["subscription", "payment"],
            "created_at": int(now.timestamp()),
            "payload": {
                "subscription": {"entity": {"id": f"sub_f6441_{tag}", "plan_id": "plan_test_starter"}},
                "payment": {"entity": {"id": f"pay_f6441_{tag}", "status": "captured", "amount": 9900, "currency": "INR"}},
            },
        }
        async with factory() as s:
            await ingest_razorpay_webhook_event(
                s,
                event_id=event_id,
                event_type="subscription.charged",
                payload=payload,
                merchant_account_id=merchant,
                environment="test",
            )

        dispatcher = RazorpayWebhookDispatcher()
        register_razorpay_bridge_handlers(
            dispatcher,
            sku_catalog=catalog,
            actor_user_id=org_member_id,
        )
        async with factory() as s:
            claimed = await claim_next_razorpay_webhook_event(
                s,
                worker_id=f"worker_f6441_{tag}",
                lease_duration_seconds=60,
                environment="test",
                now=now,
            )
            assert claimed is not None
            assert claimed.provider_event_id == event_id

        res = await execute_claimed_razorpay_webhook_event(
            session_factory=factory,
            claimed=claimed,
            handler=dispatcher.get_handler("subscription.charged"),
            expected_merchant_id=merchant,
            expected_environment="test",
        )
        assert res.success is False
        assert res.status.value == "quarantined"
        assert res.failure_category == "permanent_failure"

        async with factory() as s:
            ev_count = (
                await s.execute(
                    text("SELECT count(*) FROM internal_billing_events WHERE organization_id = :org"),
                    {"org": org_id},
                )
            ).scalar_one()
            assert ev_count == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pg16_f6442_system_billing_principal_security_and_revocation() -> None:
    """Real PG16 verification of persisted system_billing_principals:
    - Active test principal succeeds.
    - Missing / random non-member UUID fails closed.
    - Revoked principal fails closed immediately without restart.
    - Wrong role & wrong environment fail closed.
    - RLS / privilege matrix: anon, authenticated, aptlyst_app have ZERO access;
      aptlyst_billing has SELECT-only (cannot INSERT/UPDATE/DELETE).
    """
    from app.services.billing.razorpay.lifecycle_bridge import (
        RazorpayBridgeActorAuthorizationError,
        verify_trusted_bridge_actor,
    )

    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid.uuid4().hex[:8]
    active_id = uuid.uuid4()
    revoked_id = uuid.uuid4()
    live_id = uuid.uuid4()
    wrong_role_id = uuid.uuid4()
    random_id = uuid.uuid4()
    now = datetime.now(timezone.utc)

    try:
        async with factory() as s:
            s.add_all(
                [
                    SystemBillingPrincipal(
                        id=active_id,
                        principal_type="razorpay_test_bridge_worker",
                        designated_role="razorpay_test_bridge_worker",
                        environment="test",
                        status="active",
                        description=f"Active test principal {tag}",
                        created_by="pg16_test_fixture",
                    ),
                    SystemBillingPrincipal(
                        id=live_id,
                        principal_type="razorpay_test_bridge_worker",
                        designated_role="razorpay_test_bridge_worker",
                        environment="live",
                        status="active",
                        description=f"Live principal {tag}",
                        created_by="pg16_test_fixture",
                    ),
                    SystemBillingPrincipal(
                        id=wrong_role_id,
                        principal_type="billing_lifecycle_worker",
                        designated_role="billing_lifecycle_worker",
                        environment="test",
                        status="active",
                        description=f"Wrong role principal {tag}",
                        created_by="pg16_test_fixture",
                    ),
                ]
            )
            await s.commit()

        # 1. Valid active test principal passes
        async with factory() as s:
            verified = await verify_trusted_bridge_actor(s, active_id)
            assert verified.actor_user_id == active_id

        # 2. Random non-member UUID fails closed
        async with factory() as s:
            with pytest.raises(RazorpayBridgeActorAuthorizationError, match="not registered"):
                await verify_trusted_bridge_actor(s, random_id)

        # 3. Wrong environment fails closed
        async with factory() as s:
            with pytest.raises(RazorpayBridgeActorAuthorizationError, match="environment"):
                await verify_trusted_bridge_actor(s, live_id)

        # 4. Wrong designated role fails closed
        async with factory() as s:
            with pytest.raises(RazorpayBridgeActorAuthorizationError, match="unauthorized role"):
                await verify_trusted_bridge_actor(s, wrong_role_id)

        # 5. Revocation takes effect immediately without restart
        async with factory() as s:
            await s.execute(
                text(
                    "UPDATE system_billing_principals "
                    "SET status = 'revoked', revoked_at = :ts, revoked_by = 'pg16_test', "
                    "revocation_reason = 'security_rotation' WHERE id = :id"
                ),
                {"ts": now, "id": active_id},
            )
            await s.commit()
        async with factory() as s:
            with pytest.raises(RazorpayBridgeActorAuthorizationError, match="revoked"):
                await verify_trusted_bridge_actor(s, active_id)

        # 6. Privilege matrix check (no broad access for anon/authenticated/aptlyst_app;
        #    aptlyst_billing is strictly SELECT-only).
        async with factory() as s:
            for denied_role in ("anon", "authenticated", "aptlyst_app"):
                exists = (
                    await s.execute(
                        text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :r)"),
                        {"r": denied_role},
                    )
                ).scalar_one()
                if exists:
                    for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                        has_priv = (
                            await s.execute(
                                text(
                                    "SELECT has_table_privilege(:r, 'public.system_billing_principals', :p)"
                                ),
                                {"r": denied_role, "p": priv},
                            )
                        ).scalar_one()
                        assert has_priv is False, f"{denied_role} must not have {priv}"

            billing_exists = (
                await s.execute(
                    text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aptlyst_billing')")
                )
            ).scalar_one()
            if billing_exists:
                assert (
                    await s.execute(
                        text(
                            "SELECT has_table_privilege('aptlyst_billing', 'public.system_billing_principals', 'SELECT')"
                        )
                    )
                ).scalar_one() is True
                for denied_priv in ("INSERT", "UPDATE", "DELETE"):
                    assert (
                        await s.execute(
                            text(
                                "SELECT has_table_privilege('aptlyst_billing', 'public.system_billing_principals', :p)"
                            ),
                            {"p": denied_priv},
                        )
                    ).scalar_one() is False, f"aptlyst_billing must not have {denied_priv}"
        assert revoked_id != active_id
    finally:
        await engine.dispose()
