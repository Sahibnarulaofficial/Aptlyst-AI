"""Direct real PostgreSQL 16 integration tests for Stage F.5.5.4C.

Exercises the ACTUAL database objects installed by migration `f5a6b7c8d9e4`:
- `public.prepaid_session_pack_events` (RLS, default-deny, append-only trigger)
- `billing_ledger.grant_prepaid_session_pack(...)` via `SET LOCAL ROLE aptlyst_billing`
  and ephemeral HMAC admin tokens
- Real `session_accounting.record_visitor_message_session` against PostgreSQL 16:
  1. Valid purchase grant creates pack + append-only event atomically.
  2. Zero/negative quantity rejected.
  3. Idempotent replay returns existing event without double-granting.
  4. Conflicting idempotency_key reuse and conflicting purchase_reference reuse rejected.
  5. Cross-tenant, invalid HMAC, and inactive subscription rejected.
  6. Direct EXECUTE denied (`42501`) for `PUBLIC`, `anon`, `authenticated`, `service_role`, `aptlyst_app`.
  7. Append-only UPDATE/DELETE trigger blocks mutations on `prepaid_session_pack_events`.
  8. Concurrent duplicate purchase calls serialize cleanly (exact 1 pack created).
  9. Transaction rollback safety leaves zero orphan packs/events.
  10. Included monthly allowance consumed BEFORE prepaid packs; multiple packs consumed FIFO.
  11. Subscription inactivity preserves prepaid balance and blocks consumption;
      reactivation restores access immediately (zero expiry rule for prepaid packs).

Requires `POSTGRES_TEST_URL` pointing to a disposable PostgreSQL 16 database
migrated to Alembic head `f5a6b7c8d9e4`. Skips cleanly when unset.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os
import secrets
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.services.billing.session_accounting import (
    SessionSubscriptionIneligibleError,
    record_visitor_message_session,
)
from app.services.billing.session_packs import sign_session_pack_grant_token
from app.services.billing.subscription_transitions import apply_subscription_reactivated
from tests.postgres_test_guard import resolve_verified_pg_engine

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping direct PG16 Stage F.5.5.4C tests.",
)

RPC_SIG = (
    "billing_ledger.grant_prepaid_session_pack("
    "uuid, uuid, uuid, bigint, varchar, varchar, uuid, text)"
)


def _sqlstate(exc: DBAPIError) -> str | None:
    orig = getattr(exc, "orig", None)
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


def _pg_clock_epoch(conn) -> int:
    return int(
        float(
            conn.execute(text("SELECT EXTRACT(epoch FROM pg_catalog.clock_timestamp())")).scalar_one()
        )
    )


@pytest.fixture(scope="module")
def pg16_f554c_env():
    engine, _, _ = resolve_verified_pg_engine()
    assert engine is not None
    with engine.begin() as conn:
        ver_num = int(conn.execute(text("SHOW server_version_num")).scalar_one())
        assert 160000 <= ver_num < 170000, f"PostgreSQL 16 required, got {ver_num}"
        proc = conn.execute(text("SELECT to_regprocedure(:sig)"), {"sig": RPC_SIG}).scalar_one()
        assert proc is not None, f"Missing RPC {RPC_SIG}; migrate DB to f5a6b7c8d9e4."

        ad_kid = f"ad_sp_{uuid.uuid4().hex[:10]}"
        ad_secret = secrets.token_bytes(32)
        now = datetime.now(timezone.utc)
        conn.execute(
            text(
                "INSERT INTO billing_ledger.hmac_keys "
                "(key_id, audience, secret_bytes, status, not_before, expires_at, revoked_at) "
                "VALUES (:k, 'aptlyst-billing-admin', :s, 'active', :nb, NULL, NULL)"
            ),
            {"k": ad_kid, "s": ad_secret, "nb": now - timedelta(hours=1)},
        )
    try:
        yield {"engine": engine, "ad_kid": ad_kid, "ad_secret": ad_secret}
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM billing_ledger.hmac_keys WHERE key_id = :k"), {"k": ad_kid})
        engine.dispose()


def _seed_org_sub_period(
    conn,
    *,
    status: str = "active",
    inactive_since_null: bool = True,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    org_id, sub_id, bp_id, actor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    now = datetime.now(timezone.utc)
    conn.execute(
        text("INSERT INTO public.organizations (id, name) VALUES (:id, :name)"),
        {"id": org_id, "name": f"F554C Org {org_id.hex[:8]}"},
    )
    if inactive_since_null:
        conn.execute(
            text(
                "INSERT INTO public.subscriptions "
                "(id, organization_id, provider, provider_customer_id, merchant_account_id, "
                "plan_tier, status, environment, current_period_start, current_period_end, inactive_since) "
                "VALUES (:id, :org, 'razorpay', :pcid, 'default', 'starter', :st, 'test', :ps, :pe, NULL)"
            ),
            {
                "id": sub_id,
                "org": org_id,
                "pcid": f"cust_{sub_id.hex[:12]}",
                "st": status,
                "ps": now - timedelta(days=5),
                "pe": now + timedelta(days=25),
            },
        )
    else:
        conn.execute(
            text(
                "INSERT INTO public.subscriptions "
                "(id, organization_id, provider, provider_customer_id, merchant_account_id, "
                "plan_tier, status, environment, current_period_start, current_period_end, inactive_since) "
                "VALUES (:id, :org, 'razorpay', :pcid, 'default', 'starter', :st, 'test', :ps, :pe, "
                "pg_catalog.clock_timestamp() - interval '30 days')"
            ),
            {
                "id": sub_id,
                "org": org_id,
                "pcid": f"cust_{sub_id.hex[:12]}",
                "st": status,
                "ps": now - timedelta(days=40),
                "pe": now + timedelta(days=25),
            },
        )
    conn.execute(
        text(
            "INSERT INTO public.organization_billing_periods "
            "(id, organization_id, subscription_id, plan_tier, monthly_token_quota, "
            "period_start, period_end, is_active, is_blocked) "
            "VALUES (:id, :org, :sub, 'starter', 1000000, :ps, :pe, true, false)"
        ),
        {
            "id": bp_id,
            "org": org_id,
            "sub": sub_id,
            "ps": now - timedelta(days=5),
            "pe": now + timedelta(days=25),
        },
    )
    return org_id, sub_id, bp_id, actor_id


def _call_grant_pack(
    conn,
    env: dict,
    *,
    org_id: uuid.UUID,
    sub_id: uuid.UUID,
    bp_id: uuid.UUID,
    qty: int,
    ref: str,
    idem: str,
    actor_id: uuid.UUID,
    token_override: str | None = None,
):
    tok = (
        token_override
        if token_override is not None
        else sign_session_pack_grant_token(
            key_id=env["ad_kid"],
            secret_bytes=env["ad_secret"],
            organization_id=org_id,
            subscription_id=sub_id,
            billing_period_id=bp_id,
            granted_sessions=max(qty, 1),
            idempotency_key=idem,
            purchase_reference=ref,
            actor_user_id=actor_id,
            ttl_seconds=30,
            now_epoch=_pg_clock_epoch(conn),
        )
    )
    conn.execute(text("SET LOCAL ROLE aptlyst_billing"))
    row = conn.execute(
        text(
            "SELECT id, pack_id, event_type, granted_sessions, purchase_reference, "
            "idempotency_key, auth_key_id FROM billing_ledger.grant_prepaid_session_pack("
            ":o, :s, :b, :q, :r, :i, :a, :t)"
        ),
        {"o": org_id, "s": sub_id, "b": bp_id, "q": qty, "r": ref, "i": idem, "a": actor_id, "t": tok},
    ).one()
    conn.execute(text("RESET ROLE"))
    return row


def test_pg16_valid_grant_replay_conflicts_and_append_only(pg16_f554c_env) -> None:
    engine = pg16_f554c_env["engine"]
    with engine.begin() as conn:
        org_id, sub_id, bp_id, actor_id = _seed_org_sub_period(conn)
        org_b, sub_b, bp_b, actor_b = _seed_org_sub_period(conn)

        # 1. Valid purchase grant
        ev1 = _call_grant_pack(
            conn, pg16_f554c_env,
            org_id=org_id, sub_id=sub_id, bp_id=bp_id,
            qty=100, ref="pack-ref-1", idem="pack-idem-1", actor_id=actor_id,
        )
        assert ev1.event_type == "purchase_granted"
        assert ev1.granted_sessions == 100
        assert ev1.auth_key_id == pg16_f554c_env["ad_kid"]

        # 2. Exact idempotent replay -> same event & pack, no double-grant
        ev2 = _call_grant_pack(
            conn, pg16_f554c_env,
            org_id=org_id, sub_id=sub_id, bp_id=bp_id,
            qty=100, ref="pack-ref-1", idem="pack-idem-1", actor_id=actor_id,
        )
        assert ev2.id == ev1.id
        assert ev2.pack_id == ev1.pack_id

        # 3. Conflicting idempotency_key reuse (different qty)
        with pytest.raises(DBAPIError, match="idempotency_conflict_prepaid_session_pack"):
            with conn.begin_nested():
                _call_grant_pack(
                    conn, pg16_f554c_env,
                    org_id=org_id, sub_id=sub_id, bp_id=bp_id,
                    qty=200, ref="pack-ref-1", idem="pack-idem-1", actor_id=actor_id,
                )

        # 4. Conflicting purchase_reference reuse with new idempotency_key
        with pytest.raises(DBAPIError, match="idempotency_conflict_prepaid_session_pack"):
            with conn.begin_nested():
                _call_grant_pack(
                    conn, pg16_f554c_env,
                    org_id=org_id, sub_id=sub_id, bp_id=bp_id,
                    qty=100, ref="pack-ref-1", idem="pack-idem-2", actor_id=actor_id,
                )

        # 5. Zero quantity rejected
        with pytest.raises(DBAPIError, match="granted_sessions must be a positive integer"):
            with conn.begin_nested():
                _call_grant_pack(
                    conn, pg16_f554c_env,
                    org_id=org_id, sub_id=sub_id, bp_id=bp_id,
                    qty=0, ref="pack-ref-zero", idem="pack-idem-zero", actor_id=actor_id,
                )

        # 6. Cross-tenant subscription rejected
        with pytest.raises(DBAPIError, match="subscription_not_found_for_organization"):
            with conn.begin_nested():
                _call_grant_pack(
                    conn, pg16_f554c_env,
                    org_id=org_id, sub_id=sub_b, bp_id=bp_id,
                    qty=10, ref="pack-ref-xsub", idem="pack-idem-xsub", actor_id=actor_id,
                )

        # 7. Invalid HMAC token rejected
        with pytest.raises(DBAPIError):
            with conn.begin_nested():
                _call_grant_pack(
                    conn, pg16_f554c_env,
                    org_id=org_id, sub_id=sub_id, bp_id=bp_id,
                    qty=10, ref="pack-ref-badtok", idem="pack-idem-badtok", actor_id=actor_id,
                    token_override="v1.bad.payload.sig",
                )

        # 8. Append-only trigger blocks UPDATE and DELETE on prepaid_session_pack_events
        with pytest.raises(DBAPIError):
            with conn.begin_nested():
                conn.execute(
                    text("UPDATE public.prepaid_session_pack_events SET granted_sessions = 999 WHERE id = :id"),
                    {"id": ev1.id},
                )
        with pytest.raises(DBAPIError):
            with conn.begin_nested():
                conn.execute(
                    text("DELETE FROM public.prepaid_session_pack_events WHERE id = :id"),
                    {"id": ev1.id},
                )

        # Exactly 1 pack exists for org_id
        cnt = conn.execute(
            text("SELECT count(*) FROM public.prepaid_session_packs WHERE organization_id = :o"),
            {"o": org_id},
        ).scalar_one()
        assert cnt == 1


def test_pg16_execute_denied_for_non_billing_roles_and_inactive_sub_rejected(pg16_f554c_env) -> None:
    engine = pg16_f554c_env["engine"]
    with engine.begin() as conn:
        org_id, sub_id, bp_id, actor_id = _seed_org_sub_period(conn, status="canceled", inactive_since_null=False)

        assert (
            conn.execute(
                text("SELECT pg_catalog.has_function_privilege('public', :sig, 'EXECUTE')"),
                {"sig": RPC_SIG},
            ).scalar_one()
            is False
        )
        for role in ("anon", "authenticated", "service_role", "aptlyst_app"):
            with pytest.raises(DBAPIError) as exc_info:
                with conn.begin_nested():
                    conn.execute(text(f"SET LOCAL ROLE {role}"))
                    conn.execute(
                        text(
                            "SELECT * FROM billing_ledger.grant_prepaid_session_pack("
                            ":o, :s, :b, 10, 'deny-ref', 'deny-idem', :a, 'v1.bad.bad.bad')"
                        ),
                        {"o": org_id, "s": sub_id, "b": bp_id, "a": actor_id},
                    )
            assert _sqlstate(exc_info.value) == "42501", f"Expected 42501 for role {role}"

        # Inactive subscription rejected for new purchase
        with pytest.raises(DBAPIError, match="subscription_not_eligible_for_session_pack"):
            with conn.begin_nested():
                _call_grant_pack(
                    conn, pg16_f554c_env,
                    org_id=org_id, sub_id=sub_id, bp_id=bp_id,
                    qty=50, ref="inactive-ref", idem="inactive-idem", actor_id=actor_id,
                )


def test_pg16_concurrent_duplicate_purchase_and_rollback_safety(pg16_f554c_env) -> None:
    engine = pg16_f554c_env["engine"]
    with engine.begin() as conn:
        org_id, sub_id, bp_id, actor_id = _seed_org_sub_period(conn)

    # Transaction rollback safety: rolling back leaves zero packs or events
    with engine.connect() as conn:
        tx = conn.begin()
        _call_grant_pack(
            conn, pg16_f554c_env,
            org_id=org_id, sub_id=sub_id, bp_id=bp_id,
            qty=40, ref="rb-ref", idem="rb-idem", actor_id=actor_id,
        )
        tx.rollback()
    with engine.begin() as conn:
        assert conn.execute(
            text("SELECT count(*) FROM public.prepaid_session_packs WHERE organization_id = :o"),
            {"o": org_id},
        ).scalar_one() == 0

    # Concurrent duplicate purchase calls serialize on org advisory lock -> exactly 1 pack
    def worker(_: int):
        with engine.begin() as c:
            return _call_grant_pack(
                c, pg16_f554c_env,
                org_id=org_id, sub_id=sub_id, bp_id=bp_id,
                qty=75, ref="conc-ref", idem="conc-idem", actor_id=actor_id,
            ).pack_id

    with ThreadPoolExecutor(max_workers=4) as pool:
        pack_ids = list(pool.map(worker, range(4)))
    assert len(set(pack_ids)) == 1
    with engine.begin() as conn:
        assert conn.execute(
            text("SELECT count(*) FROM public.prepaid_session_packs WHERE organization_id = :o"),
            {"o": org_id},
        ).scalar_one() == 1
        assert conn.execute(
            text("SELECT count(*) FROM public.prepaid_session_pack_events WHERE organization_id = :o"),
            {"o": org_id},
        ).scalar_one() == 1


@pytest.mark.asyncio
async def test_pg16_included_first_fifo_inactivity_preserves_and_reactivation_restores(pg16_f554c_env) -> None:
    """Real PG16 end-to-end check: included monthly -> pack1 FIFO -> pack2 FIFO,
    inactivity preserves balance & blocks consumption, reactivation restores access."""
    sync_engine = pg16_f554c_env["engine"]
    with sync_engine.begin() as conn:
        org_id, sub_id, bp_id, actor_id = _seed_org_sub_period(conn)
        bot_id, conv1, conv2, conv3, conv4 = [uuid.uuid4() for _ in range(5)]
        conn.execute(
            text(
                "INSERT INTO public.chatbots (id, organization_id, name) "
                "VALUES (:id, :org, 'F554C Bot')"
            ),
            {"id": bot_id, "org": org_id},
        )
        for cid in (conv1, conv2, conv3, conv4):
            conn.execute(
                text(
                    "INSERT INTO public.conversations (id, organization_id, chatbot_id, visitor_id, status) "
                    "VALUES (:id, :org, :bot, :vid, 'active')"
                ),
                {"id": cid, "org": org_id, "bot": bot_id, "vid": f"v-{cid.hex[:8]}"},
            )
        # Monthly included allowance = 1 session
        conn.execute(
            text(
                "INSERT INTO public.session_allowances "
                "(id, organization_id, billing_period_id, granted_sessions, consumed_sessions, status) "
                "VALUES (:id, :org, :bp, 1, 0, 'active')"
            ),
            {"id": uuid.uuid4(), "org": org_id, "bp": bp_id},
        )
        # Grant pack 1 (1 session) then pack 2 (2 sessions) via real RPC
        ev1 = _call_grant_pack(
            conn, pg16_f554c_env,
            org_id=org_id, sub_id=sub_id, bp_id=bp_id,
            qty=1, ref="fifo-ref-1", idem="fifo-idem-1", actor_id=actor_id,
        )
        ev2 = _call_grant_pack(
            conn, pg16_f554c_env,
            org_id=org_id, sub_id=sub_id, bp_id=bp_id,
            qty=2, ref="fifo-ref-2", idem="fifo-idem-2", actor_id=actor_id,
        )
        # Ensure deterministic ordering for FIFO assertion
        conn.execute(
            text("UPDATE public.prepaid_session_packs SET purchased_at = clock_timestamp() - interval '2 days' WHERE id = :id"),
            {"id": ev1.pack_id},
        )
        conn.execute(
            text("UPDATE public.prepaid_session_packs SET purchased_at = clock_timestamp() - interval '1 day' WHERE id = :id"),
            {"id": ev2.pack_id},
        )

    async_engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    try:
        now = datetime.now(timezone.utc)
        # 1. First message consumes included monthly allowance
        async with factory() as s:
            r1 = await record_visitor_message_session(
                s, conversation_id=conv1, chatbot_id=bot_id,
                expected_tenant_org_id=org_id, idempotency_key="msg-1", now=now,
            )
            await s.commit()
        assert r1.allowance_source == "included_monthly"

        # 2. Second message consumes pack 1 (FIFO oldest) -> pack 1 exhausted
        async with factory() as s:
            r2 = await record_visitor_message_session(
                s, conversation_id=conv2, chatbot_id=bot_id,
                expected_tenant_org_id=org_id, idempotency_key="msg-2", now=now,
            )
            await s.commit()
        assert r2.allowance_source == "prepaid_pack"
        assert r2.session.prepaid_pack_id == ev1.pack_id

        # 3. Subscription becomes inactive (even > 30 days ago) -> prepaid balance preserved & unusable
        async with factory() as s:
            await s.execute(
                text(
                    "UPDATE public.subscriptions "
                    "SET status = 'canceled', inactive_since = clock_timestamp() - interval '30 days' "
                    "WHERE id = :id"
                ),
                {"id": sub_id},
            )
            await s.commit()

        async with factory() as s:
            with pytest.raises(SessionSubscriptionIneligibleError):
                await record_visitor_message_session(
                    s, conversation_id=conv3, chatbot_id=bot_id,
                    expected_tenant_org_id=org_id, idempotency_key="msg-3-blocked", now=now,
                )

        # Verify pack 2 balance untouched and still active
        async with factory() as s:
            p2 = (
                await s.execute(
                    text("SELECT status, granted_sessions, consumed_sessions FROM public.prepaid_session_packs WHERE id = :id"),
                    {"id": ev2.pack_id},
                )
            ).one()
        assert (p2.status, p2.granted_sessions, p2.consumed_sessions) == ("active", 2, 0)

        # 4. Reactivate subscription -> access to preserved pack 2 immediately restored
        async with factory() as s:
            await apply_subscription_reactivated(
                s, subscription_id=sub_id, organization_id=org_id,
                environment="test", effective_at=now + timedelta(minutes=1),
            )
            await s.commit()

        async with factory() as s:
            r4 = await record_visitor_message_session(
                s, conversation_id=conv4, chatbot_id=bot_id,
                expected_tenant_org_id=org_id, idempotency_key="msg-4-restored", now=now + timedelta(minutes=2),
            )
            await s.commit()
        assert r4.allowance_source == "prepaid_pack"
        assert r4.session.prepaid_pack_id == ev2.pack_id
    finally:
        await async_engine.dispose()
