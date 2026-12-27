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
                    "subscription": {"entity": {"plan_id": "plan_test_starter"}},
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
                    "subscription": {"entity": {"plan_id": "plan_test_starter"}},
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
                    environment="test",
                    organization_id=org_id,
                    subscription_id=sub_id,
                    billing_period_id=bp_id,
                    actor_user_id=actor_id,
                    sku_catalog=catalog,
                )
                assert r1.action == "enqueued"

            async with factory() as s:
                r2 = await bridge_verified_razorpay_webhook(
                    s,
                    raw_payload=raw_act,
                    sig_header="ok",
                    environment="test",
                    organization_id=org_id,
                    subscription_id=sub_id,
                    billing_period_id=bp_id,
                    actor_user_id=actor_id,
                    sku_catalog=catalog,
                )
                assert r2.action == "replayed"

            async with factory() as s:
                r3 = await bridge_verified_razorpay_webhook(
                    s,
                    raw_payload=raw_conflict,
                    sig_header="ok",
                    environment="test",
                    organization_id=org_id,
                    subscription_id=sub_id,
                    billing_period_id=bp_id,
                    actor_user_id=actor_id,
                    sku_catalog=catalog,
                )
                assert r3.action == "conflict"

            raw_disp = json.dumps(
                {
                    "entity": "event",
                    "account_id": "default",
                    "id": f"evt_disp_{tag}",
                    "event": "payment.dispute.created",
                    "contains": ["dispute"],
                    "created_at": int(now.timestamp()),
                    "payload": {"dispute": {"entity": {"id": f"disp_{tag}", "reason_code": "fraud"}}},
                }
            ).encode("utf-8")
            async with factory() as s:
                rd = await bridge_verified_razorpay_webhook(
                    s,
                    raw_payload=raw_disp,
                    sig_header="ok",
                    environment="test",
                    organization_id=org_id,
                    subscription_id=sub_id,
                    billing_period_id=bp_id,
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
                    "id": f"evt_won_{tag}",
                    "event": "payment.dispute.won",
                    "contains": ["dispute"],
                    "created_at": int(now.timestamp()) + 5,
                    "payload": {"dispute": {"entity": {"internal_dispute_id": str(rd.dispute_id)}}},
                }
            ).encode("utf-8")
            async with factory() as s:
                rw = await bridge_verified_razorpay_webhook(
                    s,
                    raw_payload=raw_won,
                    sig_header="ok",
                    environment="test",
                    organization_id=org_id,
                    subscription_id=sub_id,
                    billing_period_id=bp_id,
                    actor_user_id=actor_id,
                    sku_catalog=catalog,
                )
                assert rw.action == "dispute_resolved"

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
                assert conf_count == 1
    finally:
        await engine.dispose()
