"""Stage F.6.5 — Complete Razorpay test-mode end-to-end PG16 integration verification.

Exercises the FULL real application path against PostgreSQL 16 (NO live Razorpay API,
NO sandbox delivery, NO manual handler registration for the normal startup path):

    FastAPI POST /api/v1/billing/razorpay/webhook
      -> HMAC-SHA256 verification on exact raw bytes
      -> envelope validation & event-ID extraction
      -> durable billing_webhook_events staging (+ 409 conflict detection)
      -> normal run_worker() bootstrap (NO custom dispatcher, NO manual register)
      -> leased claim (FOR UPDATE SKIP LOCKED)
      -> persisted system_billing_principals authorization
      -> bridge_staged_razorpay_event() inside savepoint
      -> atomic commit to internal_billing_events / billing_disputes / quarantine
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from types import SimpleNamespace
from unittest.mock import patch
import uuid

from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
import pytest
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.session import get_db
from app.main import app
from app.models.billing import OrganizationBillingPeriod
from app.models.organization import Organization
from app.models.subscription import Subscription, SubscriptionStatus
from app.models.system_principal import SystemBillingPrincipal
from app.services.billing.razorpay.lifecycle_bridge import (
    AGREEMENT_OWNED_EVENT_TYPES,
    BRIDGE_WORKER_EVENT_TYPES,
)
from app.services.billing.razorpay.webhook_engine import (
    RazorpayDatabaseRetryableError,
    claim_next_razorpay_webhook_event,
    default_razorpay_dispatcher,
    execute_claimed_razorpay_webhook_event,
)
from app.workers import razorpay_webhook_worker as rww

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping Stage F.6.5 real PG16 E2E tests.",
)

_TEST_WEBHOOK_SECRET = "f65_test_only_hmac_webhook_secret_32bytes!"


def _sign(raw_body: bytes) -> str:
    return hmac.new(
        _TEST_WEBHOOK_SECRET.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()


def _make_event_bytes(
    *,
    account_id: str,
    event: str,
    contains: list[str],
    created_at: int,
    payload: dict,
) -> bytes:
    return json.dumps(
        {
            "entity": "event",
            "account_id": account_id,
            "event": event,
            "contains": contains,
            "created_at": created_at,
            "payload": payload,
        },
        separators=(",", ":"),
    ).encode("utf-8")


async def _provision_ephemeral_test_principal(
    db: AsyncSession,
    *,
    principal_id: uuid.UUID,
    description: str,
    created_by: str = "f65_ephemeral_test_fixture",
) -> None:
    """Idempotently provision a test-only system principal WITHOUT reactivating revoked rows."""
    stmt = (
        pg_insert(SystemBillingPrincipal)
        .values(
            id=principal_id,
            principal_type="razorpay_test_bridge_worker",
            designated_role="razorpay_test_bridge_worker",
            environment="test",
            status="active",
            description=description,
            created_by=created_by,
        )
        .on_conflict_do_nothing(index_elements=["id"])
    )
    await db.execute(stmt)
    await db.commit()


def _clear_bridge_handlers() -> None:
    for ev in BRIDGE_WORKER_EVENT_TYPES:
        existing = default_razorpay_dispatcher.get_handler(ev)
        if existing is not None and getattr(existing, "_is_razorpay_test_bridge_handler", False):
            default_razorpay_dispatcher.unregister(ev)


@pytest.mark.asyncio
async def test_pg16_f65_http_ingress_bootstrap_worker_complete_flow() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid.uuid4().hex[:8]
    merchant = f"acc_f65_{tag}"
    actor_id = uuid.uuid4()
    revoked_probe_id = uuid.uuid4()
    now = datetime.now(timezone.utc)

    catalog_json = json.dumps(
        {
            "plans": {
                "plan_f65_starter": {
                    "provider_plan_id": "plan_f65_starter",
                    "plan_tier": "starter",
                    "expected_amount_minor_units": 9900,
                    "expected_currency": "INR",
                }
            },
            "addons": {
                "sku_f65_topup": {
                    "sku_code": "sku_f65_topup",
                    "sku_type": "credit_top_up",
                    "expected_amount_minor_units": 5000,
                    "expected_currency": "INR",
                    "top_up_micro_credits": 500_000_000,
                }
            },
        }
    )
    cfg = SimpleNamespace(
        environment="development",
        razorpay_enabled=True,
        razorpay_environment="test",
        razorpay_merchant_account_id=merchant,
        razorpay_webhook_secret=SecretStr(_TEST_WEBHOOK_SECRET),
        razorpay_test_bridge_enabled=True,
        razorpay_test_bridge_system_actor_id=str(actor_id),
        razorpay_test_bridge_sku_catalog_json=SecretStr(catalog_json),
        validate_webhook_worker_configuration=lambda: None,
    )

    async def _override_get_db():
        async with factory() as s:
            yield s

    org_id, sub_id, bp_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    try:
        async with factory() as s:
            # Provision idempotently twice.
            await _provision_ephemeral_test_principal(
                s, principal_id=actor_id, description=f"F65 test principal {tag}"
            )
            await _provision_ephemeral_test_principal(
                s, principal_id=actor_id, description=f"F65 test principal duplicate {tag}"
            )
            # Revoked principal must NOT be silently reactivated by re-provisioning.
            await _provision_ephemeral_test_principal(
                s, principal_id=revoked_probe_id, description=f"F65 revoked probe {tag}"
            )
            await s.execute(
                text(
                    "UPDATE system_billing_principals "
                    "SET status='revoked', revoked_at=:ts, revoked_by='f65_test' "
                    "WHERE id=:id"
                ),
                {"ts": now, "id": revoked_probe_id},
            )
            await s.commit()
            await _provision_ephemeral_test_principal(
                s, principal_id=revoked_probe_id, description=f"F65 attempt reactivate {tag}"
            )
            probe_status = (
                await s.execute(
                    text("SELECT status FROM system_billing_principals WHERE id=:id"),
                    {"id": revoked_probe_id},
                )
            ).scalar_one()
            assert probe_status == "revoked"

            s.add(Organization(id=org_id, name=f"F65 Org {tag}"))
            await s.flush()
            s.add(
                Subscription(
                    id=sub_id,
                    organization_id=org_id,
                    provider="razorpay",
                    provider_customer_id=f"cust_f65_{tag}",
                    provider_subscription_id=f"sub_f65_{tag}",
                    provider_plan_id="plan_f65_starter",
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

        app.dependency_overrides[get_db] = _override_get_db
        with (
            patch("app.services.billing.razorpay.webhook_ingress.settings", cfg),
            patch("app.services.billing.razorpay.lifecycle_bridge.settings", cfg),
            patch.object(rww, "settings", cfg),
            patch.object(rww, "setup_signal_handlers"),
        ):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                async def _post(event_id: str, raw: bytes, sig: str | None = None):
                    return await client.post(
                        "/api/v1/billing/razorpay/webhook",
                        content=raw,
                        headers={
                            "Content-Type": "application/json",
                            "X-Razorpay-Signature": sig if sig is not None else _sign(raw),
                            "X-Razorpay-Event-Id": event_id,
                        },
                    )

                ts = int(now.timestamp())
                # 1. Invalid signature -> 400
                valid_chg_bytes = _make_event_bytes(
                    account_id=merchant,
                    event="subscription.charged",
                    contains=["subscription", "payment"],
                    created_at=ts,
                    payload={
                        "subscription": {"entity": {"id": f"sub_f65_{tag}", "plan_id": "plan_f65_starter"}},
                        "payment": {"entity": {"id": f"pay_f65_ok_{tag}", "status": "captured", "amount": 9900, "currency": "INR"}},
                    },
                )
                r_bad_sig = await _post(f"evt_f65_badsig_{tag}", valid_chg_bytes, sig="0" * 64)
                assert r_bad_sig.status_code == 400

                # 2. Valid captured renewal -> 200 pending
                eid_ok = f"evt_f65_ok_{tag}"
                r_ok = await _post(eid_ok, valid_chg_bytes)
                assert r_ok.status_code == 200
                assert r_ok.json()["status"] == "pending"

                # 3. Exact duplicate -> 200 duplicate
                r_dup = await _post(eid_ok, valid_chg_bytes)
                assert r_dup.status_code == 200
                assert r_dup.json()["status"] == "duplicate"

                # 4. Same event ID, different payload digest -> 409 Conflict
                conf_bytes = _make_event_bytes(
                    account_id=merchant,
                    event="subscription.charged",
                    contains=["subscription", "payment"],
                    created_at=ts + 1,
                    payload={
                        "subscription": {"entity": {"id": f"sub_f65_{tag}", "plan_id": "plan_f65_starter"}},
                        "payment": {"entity": {"id": f"pay_f65_alt_{tag}", "status": "captured", "amount": 9900, "currency": "INR"}},
                    },
                )
                r_conf = await _post(eid_ok, conf_bytes)
                assert r_conf.status_code == 409

                # 5. Valid captured credit top-up order.paid -> 200
                eid_topup = f"evt_f65_topup_{tag}"
                r_topup = await _post(
                    eid_topup,
                    _make_event_bytes(
                        account_id=merchant,
                        event="order.paid",
                        contains=["payment"],
                        created_at=ts + 2,
                        payload={
                            "payment": {
                                "entity": {
                                    "id": f"pay_f65_top_{tag}",
                                    "subscription_id": f"sub_f65_{tag}",
                                    "status": "captured",
                                    "amount": 5000,
                                    "currency": "INR",
                                    "notes": {"sku_code": "sku_f65_topup"},
                                }
                            }
                        },
                    ),
                )
                assert r_topup.status_code == 200

                # 6. Amount mismatch, currency mismatch, uncaptured, missing sub, unknown event
                eid_amt = f"evt_f65_amt_{tag}"
                assert (
                    await _post(
                        eid_amt,
                        _make_event_bytes(
                            account_id=merchant,
                            event="subscription.charged",
                            contains=["subscription", "payment"],
                            created_at=ts + 3,
                            payload={
                                "subscription": {"entity": {"id": f"sub_f65_{tag}", "plan_id": "plan_f65_starter"}},
                                "payment": {"entity": {"id": f"pay_f65_amt_{tag}", "status": "captured", "amount": 111, "currency": "INR"}},
                            },
                        ),
                    )
                ).status_code == 200

                eid_cur = f"evt_f65_cur_{tag}"
                assert (
                    await _post(
                        eid_cur,
                        _make_event_bytes(
                            account_id=merchant,
                            event="subscription.charged",
                            contains=["subscription", "payment"],
                            created_at=ts + 4,
                            payload={
                                "subscription": {"entity": {"id": f"sub_f65_{tag}", "plan_id": "plan_f65_starter"}},
                                "payment": {"entity": {"id": f"pay_f65_cur_{tag}", "status": "captured", "amount": 9900, "currency": "USD"}},
                            },
                        ),
                    )
                ).status_code == 200

                eid_uncap = f"evt_f65_uncap_{tag}"
                assert (
                    await _post(
                        eid_uncap,
                        _make_event_bytes(
                            account_id=merchant,
                            event="subscription.charged",
                            contains=["subscription", "payment"],
                            created_at=ts + 5,
                            payload={
                                "subscription": {"entity": {"id": f"sub_f65_{tag}", "plan_id": "plan_f65_starter"}},
                                "payment": {"entity": {"id": f"pay_f65_uncap_{tag}", "status": "authorized", "amount": 9900, "currency": "INR"}},
                            },
                        ),
                    )
                ).status_code == 200

                eid_nopro = f"evt_f65_nosub_{tag}"
                assert (
                    await _post(
                        eid_nopro,
                        _make_event_bytes(
                            account_id=merchant,
                            event="payment.failed",
                            contains=["payment"],
                            created_at=ts + 6,
                            payload={"payment": {"entity": {"id": f"pay_f65_nosub_{tag}"}}},
                        ),
                    )
                ).status_code == 200

                eid_unk = f"evt_f65_unk_{tag}"
                assert (
                    await _post(
                        eid_unk,
                        _make_event_bytes(
                            account_id=merchant,
                            event="unknown.event.f65",
                            contains=[],
                            created_at=ts + 7,
                            payload={},
                        ),
                    )
                ).status_code == 200

                # 7. Refund event deferred without auto-approval
                eid_ref = f"evt_f65_ref_{tag}"
                assert (
                    await _post(
                        eid_ref,
                        _make_event_bytes(
                            account_id=merchant,
                            event="refund.processed",
                            contains=["refund"],
                            created_at=ts + 8,
                            payload={"refund": {"entity": {"id": f"rfnd_f65_{tag}", "amount": 9900}}},
                        ),
                    )
                ).status_code == 200

                # 8. Dispute open -> won
                eid_d_open = f"evt_f65_dopen_{tag}"
                eid_d_won = f"evt_f65_dwon_{tag}"
                assert (
                    await _post(
                        eid_d_open,
                        _make_event_bytes(
                            account_id=merchant,
                            event="payment.dispute.created",
                            contains=["subscription", "dispute"],
                            created_at=ts + 9,
                            payload={
                                "subscription": {"entity": {"id": f"sub_f65_{tag}"}},
                                "dispute": {"entity": {"id": f"disp_f65_{tag}", "reason_code": "fraud"}},
                            },
                        ),
                    )
                ).status_code == 200
                assert (
                    await _post(
                        eid_d_won,
                        _make_event_bytes(
                            account_id=merchant,
                            event="payment.dispute.won",
                            contains=["subscription", "dispute"],
                            created_at=ts + 10,
                            payload={
                                "subscription": {"entity": {"id": f"sub_f65_{tag}"}},
                                "dispute": {"entity": {"id": f"disp_f65_{tag}"}},
                            },
                        ),
                    )
                ).status_code == 200

            # Clear any prior bridge handlers to prove normal run_worker() registers them!
            _clear_bridge_handlers()
            rc = await rww.run_worker(
                run_once_only=True,
                session_factory=factory,
                environment="test",
                merchant_account_id=merchant,
                batch_size=30,
            )
            assert rc == 0

            # Confirm agreement handlers remain registered alongside bootstrapped bridge handlers.
            for ag_ev in AGREEMENT_OWNED_EVENT_TYPES:
                assert default_razorpay_dispatcher.has_handler(ag_ev)
            for br_ev in BRIDGE_WORKER_EVENT_TYPES:
                assert default_razorpay_dispatcher.has_handler(br_ev)

        async with factory() as s:
            statuses = dict(
                (
                    await s.execute(
                        text(
                            "SELECT provider_event_id, status::text FROM billing_webhook_events "
                            "WHERE merchant_account_id = :m"
                        ),
                        {"m": merchant},
                    )
                ).all()
            )
            assert f"evt_f65_badsig_{tag}" not in statuses
            assert statuses[eid_ok] == "processed"
            assert statuses[eid_topup] == "processed"
            assert statuses[eid_ref] == "processed"
            assert statuses[eid_d_open] == "processed"
            assert statuses[eid_d_won] == "processed"
            assert statuses[eid_amt] == "quarantined"
            assert statuses[eid_cur] == "quarantined"
            assert statuses[eid_uncap] == "quarantined"
            assert statuses[eid_nopro] == "quarantined"
            assert statuses[eid_unk] == "quarantined"

            # Verify ONLY the 2 legitimate lifecycle events were enqueued (zero from rejected/quarantined).
            rows = (
                await s.execute(
                    text(
                        "SELECT event_type FROM internal_billing_events "
                        "WHERE organization_id = :org ORDER BY event_type"
                    ),
                    {"org": org_id},
                )
            ).scalars().all()
            assert rows == ["subscription_renewed", "top_up_purchased"]

            # Zero auto-created refund approvals.
            refund_approvals = (
                await s.execute(
                    text("SELECT count(*) FROM billing_refund_approvals WHERE organization_id = :org"),
                    {"org": org_id},
                )
            ).scalar_one()
            assert refund_approvals == 0

            # Dispute resolved cleanly as 'won' with dispute_frozen=False.
            disp_state = (
                await s.execute(
                    text("SELECT dispute_frozen, dispute_status FROM subscriptions WHERE id = :id"),
                    {"id": sub_id},
                )
            ).one()
            assert disp_state[0] is False
            assert disp_state[1] == "won"
    finally:
        app.dependency_overrides.pop(get_db, None)
        _clear_bridge_handlers()
        await engine.dispose()


@pytest.mark.asyncio
async def test_pg16_f65_retryable_db_error_and_successful_retry() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid.uuid4().hex[:8]
    merchant = f"acc_f65r_{tag}"
    actor_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    org_id, sub_id, bp_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    catalog_json = json.dumps(
        {
            "plans": {
                "plan_f65_starter": {
                    "provider_plan_id": "plan_f65_starter",
                    "plan_tier": "starter",
                    "expected_amount_minor_units": 9900,
                    "expected_currency": "INR",
                }
            }
        }
    )
    cfg = SimpleNamespace(
        environment="development",
        razorpay_enabled=True,
        razorpay_environment="test",
        razorpay_merchant_account_id=merchant,
        razorpay_webhook_secret=SecretStr(_TEST_WEBHOOK_SECRET),
        razorpay_test_bridge_enabled=True,
        razorpay_test_bridge_system_actor_id=str(actor_id),
        razorpay_test_bridge_sku_catalog_json=SecretStr(catalog_json),
        validate_webhook_worker_configuration=lambda: None,
    )

    try:
        async with factory() as s:
            await _provision_ephemeral_test_principal(
                s, principal_id=actor_id, description=f"F65 retry principal {tag}"
            )
            s.add(Organization(id=org_id, name=f"F65 Retry Org {tag}"))
            await s.flush()
            s.add(
                Subscription(
                    id=sub_id,
                    organization_id=org_id,
                    provider="razorpay",
                    provider_customer_id=f"cust_f65r_{tag}",
                    provider_subscription_id=f"sub_f65r_{tag}",
                    provider_plan_id="plan_f65_starter",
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

        from app.services.billing.razorpay.webhook_ingress import ingest_razorpay_webhook_event

        eid = f"evt_f65_retry_{tag}"
        payload = {
            "entity": "event",
            "account_id": merchant,
            "event": "payment.failed",
            "contains": ["subscription"],
            "created_at": int(now.timestamp()),
            "payload": {"subscription": {"entity": {"id": f"sub_f65r_{tag}"}}},
        }
        async with factory() as s:
            await ingest_razorpay_webhook_event(
                s,
                event_id=eid,
                event_type="payment.failed",
                payload=payload,
                merchant_account_id=merchant,
                environment="test",
            )

        # Attempt 1: transient DB error -> status='failed', attempts=1, next_retry_at set.
        async with factory() as s:
            claimed1 = await claim_next_razorpay_webhook_event(
                s, worker_id="w_retry_1", environment="test", now=now
            )
            assert claimed1 is not None
            assert claimed1.provider_event_id == eid

        async def _transient_fail(claimed, db):
            raise RazorpayDatabaseRetryableError("simulated transient serialization conflict")

        res1 = await execute_claimed_razorpay_webhook_event(
            session_factory=factory,
            claimed=claimed1,
            handler=_transient_fail,
            expected_merchant_id=merchant,
            expected_environment="test",
            now_fn=lambda: now,
        )
        assert res1.success is False
        assert res1.status.value == "failed"
        assert res1.attempts == 1

        # Make eligible immediately and process through normal run_worker() bootstrap.
        async with factory() as s:
            await s.execute(
                text(
                    "UPDATE billing_webhook_events SET next_retry_at = :ts "
                    "WHERE provider_event_id = :eid"
                ),
                {"ts": now - timedelta(seconds=1), "eid": eid},
            )
            await s.commit()

        _clear_bridge_handlers()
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
                batch_size=10,
            )
            assert rc == 0

        async with factory() as s:
            row = (
                await s.execute(
                    text(
                        "SELECT status::text, attempts FROM billing_webhook_events "
                        "WHERE provider_event_id = :eid"
                    ),
                    {"eid": eid},
                )
            ).one()
            assert row[0] == "processed"
            assert row[1] == 1
            ev_count = (
                await s.execute(
                    text(
                        "SELECT count(*) FROM internal_billing_events "
                        "WHERE organization_id = :org AND event_type = 'subscription_payment_failed'"
                    ),
                    {"org": org_id},
                )
            ).scalar_one()
            assert ev_count == 1
    finally:
        _clear_bridge_handlers()
        await engine.dispose()
