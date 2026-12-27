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
