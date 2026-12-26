"""Direct real PostgreSQL 16 verification for `billing_ledger.expire_inactive_purchased_account`.

Exercises the ACTUAL SQL function installed by migration `d3e4f5a6b7c2` using
`SET LOCAL ROLE aptlyst_billing` and ephemeral test-only HMAC tokens:
1. Valid `aptlyst_billing` invocation with HMAC admin token succeeds at/after 10d.
2. Rejection before the 10-day inactivity deadline (`purchased_credit_expiry_not_due`).
3. Two independent connections prove the `public.subscriptions` `FOR UPDATE` lock
   serializes expiry against reactivation.
4. Duplicate expiry replay is idempotent (same lifecycle event id, no double-debit).
5. Outstanding reservation transitions to `closing` and auto-closes on final release.
6. Cross-tenant, wrong-subscription (`subscription_not_found_for_organization`), and
   invalid-token calls fail closed.
7. Direct `EXECUTE` is denied (`42501`) for `PUBLIC`, `anon`, `authenticated`,
   `service_role`, and `aptlyst_app`.
8. Stale expiry after reactivation is rejected (`subscription_not_inactive`).

Requires `POSTGRES_TEST_URL` pointing to a disposable PostgreSQL 16 database
migrated to Alembic head `d3e4f5a6b7c2`. Skips cleanly when unset.
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import os
import secrets
import threading
import time
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from tests.postgres_test_guard import resolve_verified_pg_engine

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping direct PG16 atomic expiry RPC tests.",
)

AUD_RUNTIME = "aptlyst-billing-runtime"
AUD_ADMIN = "aptlyst-billing-admin"
RPC_SIG = (
    "billing_ledger.expire_inactive_purchased_account("
    "uuid, uuid, uuid, uuid, varchar, uuid, text)"
)


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_str(val: str | None) -> str:
    if val is None:
        return "-"
    return _b64u(val.encode("utf-8"))


def _sha256_hex(val: str) -> str:
    return hashlib.sha256(val.encode("utf-8")).hexdigest()


def _sign_token(secret: bytes, parts: list[str]) -> str:
    payload_bytes = "|".join(parts).encode("utf-8")
    payload_b64 = _b64u(payload_bytes)
    mac_b64 = _b64u(hmac.new(secret, payload_bytes, hashlib.sha256).digest())
    return f"v1.{parts[1]}.{payload_b64}.{mac_b64}"


def _admin_token(
    key_id: str,
    secret: bytes,
    op: str,
    org_id: uuid.UUID,
    acct_id: uuid.UUID | None,
    bp_id: uuid.UUID,
    pool: str,
    amount: int | None,
    idem: str,
    exp: int,
    actor_id: uuid.UUID,
    *,
    reason: str | None = None,
    reverses_id: uuid.UUID | None = None,
) -> str:
    return _sign_token(
        secret,
        [
            "v1",
            key_id,
            AUD_ADMIN,
            op,
            str(org_id),
            str(acct_id) if acct_id is not None else "-",
            str(bp_id),
            _b64u_str(pool),
            str(amount) if amount is not None else "-",
            _b64u_str(idem),
            str(exp),
            str(reverses_id) if reverses_id is not None else "-",
            _sha256_hex(reason) if reason is not None else "-",
            str(actor_id),
        ],
    )


def _runtime_token(
    key_id: str,
    secret: bytes,
    op: str,
    org_id: uuid.UUID,
    acct_id: uuid.UUID,
    bp_id: uuid.UUID,
    pool: str,
    amount: int,
    idem: str,
    exp: int,
    task_id: uuid.UUID | None = None,
    provider: str = "google_gemini",
    model: str = "gemini-2.5-flash",
    conv_ver: str = "v1",
) -> str:
    return _sign_token(
        secret,
        [
            "v1",
            key_id,
            AUD_RUNTIME,
            op,
            str(org_id),
            str(acct_id),
            str(bp_id),
            _b64u_str(pool),
            str(amount),
            _b64u_str(idem),
            str(exp),
            str(task_id) if task_id is not None else "-",
            _b64u_str(provider),
            _b64u_str(model),
            _b64u_str(conv_ver),
        ],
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
def pg16_rpc_env():
    engine, _, _ = resolve_verified_pg_engine()
    assert engine is not None
    with engine.begin() as conn:
        ver_num = int(conn.execute(text("SHOW server_version_num")).scalar_one())
        assert 160000 <= ver_num < 170000, f"PostgreSQL 16 required, got {ver_num}"
        proc = conn.execute(text("SELECT to_regprocedure(:sig)"), {"sig": RPC_SIG}).scalar_one()
        assert proc is not None, f"Missing RPC {RPC_SIG}; migrate DB to d3e4f5a6b7c2."

        ad_kid = f"ad_exp_{uuid.uuid4().hex[:10]}"
        rt_kid = f"rt_exp_{uuid.uuid4().hex[:10]}"
        ad_secret = secrets.token_bytes(32)
        rt_secret = secrets.token_bytes(32)
        now = datetime.now(timezone.utc)
        for kid, aud, sec in (
            (ad_kid, AUD_ADMIN, ad_secret),
            (rt_kid, AUD_RUNTIME, rt_secret),
        ):
            conn.execute(
                text(
                    "INSERT INTO billing_ledger.hmac_keys "
                    "(key_id, audience, secret_bytes, status, not_before, expires_at, revoked_at) "
                    "VALUES (:k, :a, :s, 'active', :nb, NULL, NULL)"
                ),
                {"k": kid, "a": aud, "s": sec, "nb": now - timedelta(hours=1)},
            )
    try:
        yield {
            "engine": engine,
            "ad_kid": ad_kid,
            "ad_secret": ad_secret,
            "rt_kid": rt_kid,
            "rt_secret": rt_secret,
        }
    finally:
        with engine.begin() as conn:
            conn.execute(
                text("DELETE FROM billing_ledger.hmac_keys WHERE key_id IN (:a, :r)"),
                {"a": ad_kid, "r": rt_kid},
            )
        engine.dispose()


def _seed_org_sub_period(
    conn,
    *,
    status: str = "canceled",
    inactive_interval: str | None = "10 days 1 minute",
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    org_id, sub_id, bp_id, actor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    now = datetime.now(timezone.utc)
    conn.execute(
        text("INSERT INTO public.organizations (id, name) VALUES (:id, :name)"),
        {"id": org_id, "name": f"RPC Exp Org {org_id.hex[:8]}"},
    )
    if inactive_interval is None:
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
                "ps": now - timedelta(days=30),
                "pe": now + timedelta(days=30),
            },
        )
    else:
        conn.execute(
            text(
                f"INSERT INTO public.subscriptions "
                f"(id, organization_id, provider, provider_customer_id, merchant_account_id, "
                f"plan_tier, status, environment, current_period_start, current_period_end, inactive_since) "
                f"VALUES (:id, :org, 'razorpay', :pcid, 'default', 'starter', :st, 'test', :ps, :pe, "
                f"pg_catalog.clock_timestamp() - interval '{inactive_interval}')"
            ),
            {
                "id": sub_id,
                "org": org_id,
                "pcid": f"cust_{sub_id.hex[:12]}",
                "st": status,
                "ps": now - timedelta(days=30),
                "pe": now + timedelta(days=30),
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
            "ps": now - timedelta(days=30),
            "pe": now + timedelta(days=30),
        },
    )
    return org_id, sub_id, bp_id, actor_id


def _provision_and_grant_purchased(
    conn,
    env: dict,
    org_id: uuid.UUID,
    bp_id: uuid.UUID,
    actor_id: uuid.UUID,
    amount: int = 100,
) -> uuid.UUID:
    exp = _pg_clock_epoch(conn) + 30
    prov_idem = f"prov-{uuid.uuid4().hex[:12]}"
    grant_idem = f"grant-{uuid.uuid4().hex[:12]}"

    conn.execute(text("SET LOCAL ROLE aptlyst_billing"))
    prov_tok = _admin_token(
        env["ad_kid"], env["ad_secret"], "provision",
        org_id, None, bp_id, "purchased", None, prov_idem, exp, actor_id,
    )
    acct_id = conn.execute(
        text(
            "SELECT id FROM billing_ledger.provision_credit_account("
            ":o, :b, 'purchased', :idem, :a, :t)"
        ),
        {"o": org_id, "b": bp_id, "idem": prov_idem, "a": actor_id, "t": prov_tok},
    ).scalar_one()

    grant_tok = _admin_token(
        env["ad_kid"], env["ad_secret"], "renewal_grant",
        org_id, acct_id, bp_id, "purchased", amount, grant_idem, exp, actor_id,
        reason="purchased top-up seed",
    )
    conn.execute(
        text(
            "SELECT id FROM billing_ledger.grant_renewal_credits("
            ":o, :ac, :b, 'purchased', :amt, :idem, 'purchased top-up seed', :a, :t)"
        ),
        {
            "o": org_id,
            "ac": acct_id,
            "b": bp_id,
            "amt": amount,
            "idem": grant_idem,
            "a": actor_id,
            "t": grant_tok,
        },
    )
    conn.execute(text("RESET ROLE"))
    return acct_id


def _call_expire_rpc(
    conn,
    env: dict,
    *,
    org_id: uuid.UUID,
    sub_id: uuid.UUID,
    acct_id: uuid.UUID,
    bp_id: uuid.UUID,
    idem: str,
    actor_id: uuid.UUID,
    token_override: str | None = None,
):
    exp = _pg_clock_epoch(conn) + 30
    tok = token_override if token_override is not None else _admin_token(
        env["ad_kid"], env["ad_secret"], "expiry",
        org_id, acct_id, bp_id, "purchased", None, idem, exp, actor_id,
    )
    conn.execute(text("SET LOCAL ROLE aptlyst_billing"))
    row = conn.execute(
        text(
            "SELECT id, event_type, new_status, expired_amount "
            "FROM billing_ledger.expire_inactive_purchased_account("
            ":o, :s, :ac, :b, :idem, :a, :t)"
        ),
        {
            "o": org_id,
            "s": sub_id,
            "ac": acct_id,
            "b": bp_id,
            "idem": idem,
            "a": actor_id,
            "t": tok,
        },
    ).one()
    conn.execute(text("RESET ROLE"))
    return row


def test_direct_rpc_rejects_before_10_days(pg16_rpc_env) -> None:
    engine = pg16_rpc_env["engine"]
    with engine.begin() as conn:
        org_id, sub_id, bp_id, actor_id = _seed_org_sub_period(
            conn, status="canceled", inactive_interval="9 days 23 hours 59 minutes"
        )
        acct_id = _provision_and_grant_purchased(conn, pg16_rpc_env, org_id, bp_id, actor_id, 100)
        with pytest.raises(DBAPIError, match="purchased_credit_expiry_not_due"):
            with conn.begin_nested():
                _call_expire_rpc(
                    conn, pg16_rpc_env,
                    org_id=org_id, sub_id=sub_id, acct_id=acct_id, bp_id=bp_id,
                    idem=f"early-{uuid.uuid4().hex[:8]}", actor_id=actor_id,
                )


def test_direct_rpc_expires_at_deadline_and_replay_is_idempotent(pg16_rpc_env) -> None:
    engine = pg16_rpc_env["engine"]
    idem = f"exp-{uuid.uuid4().hex[:12]}"
    with engine.begin() as conn:
        org_id, sub_id, bp_id, actor_id = _seed_org_sub_period(
            conn, status="canceled", inactive_interval="10 days"
        )
        acct_id = _provision_and_grant_purchased(conn, pg16_rpc_env, org_id, bp_id, actor_id, 120)

        ev1 = _call_expire_rpc(
            conn, pg16_rpc_env,
            org_id=org_id, sub_id=sub_id, acct_id=acct_id, bp_id=bp_id,
            idem=idem, actor_id=actor_id,
        )
        assert (ev1.event_type, ev1.new_status, ev1.expired_amount) == ("expired_to_closed", "closed", 120)

        # Duplicate replay returns identical lifecycle event without double-debiting
        ev2 = _call_expire_rpc(
            conn, pg16_rpc_env,
            org_id=org_id, sub_id=sub_id, acct_id=acct_id, bp_id=bp_id,
            idem=idem, actor_id=actor_id,
        )
        assert ev2.id == ev1.id
        assert (ev2.event_type, ev2.new_status, ev2.expired_amount) == ("expired_to_closed", "closed", 120)

        acct = conn.execute(
            text("SELECT status, expired_credits FROM public.credit_accounts WHERE id = :id"),
            {"id": acct_id},
        ).one()
        assert (acct.status, acct.expired_credits) == ("closed", 120)


def test_direct_rpc_outstanding_reservation_enters_closing_then_closes(pg16_rpc_env) -> None:
    engine = pg16_rpc_env["engine"]
    with engine.begin() as conn:
        org_id, sub_id, bp_id, actor_id = _seed_org_sub_period(
            conn, status="unpaid", inactive_interval="10 days 5 minutes"
        )
        acct_id = _provision_and_grant_purchased(conn, pg16_rpc_env, org_id, bp_id, actor_id, 80)

        # Reserve 30 credits as aptlyst_app (leaves available = 50)
        exp = _pg_clock_epoch(conn) + 30
        res_idem = f"res-{uuid.uuid4().hex[:10]}"
        rel_idem = f"rel-{uuid.uuid4().hex[:10]}"
        task_id = uuid.uuid4()
        res_tok = _runtime_token(
            pg16_rpc_env["rt_kid"], pg16_rpc_env["rt_secret"], "reserve",
            org_id, acct_id, bp_id, "purchased", 30, res_idem, exp, task_id=task_id,
        )
        conn.execute(text("SET LOCAL ROLE aptlyst_app"))
        conn.execute(
            text(
                "SELECT id FROM billing_ledger.reserve_credits("
                ":o, :ac, :b, 'purchased', 30, :idem, :task, "
                "'google_gemini', 'gemini-2.5-flash', 'v1', :t)"
            ),
            {"o": org_id, "ac": acct_id, "b": bp_id, "idem": res_idem, "task": task_id, "t": res_tok},
        )
        conn.execute(text("RESET ROLE"))

        ev = _call_expire_rpc(
            conn, pg16_rpc_env,
            org_id=org_id, sub_id=sub_id, acct_id=acct_id, bp_id=bp_id,
            idem=f"exp-cl-{uuid.uuid4().hex[:8]}", actor_id=actor_id,
        )
        assert (ev.event_type, ev.new_status, ev.expired_amount) == ("expired_to_closing", "closing", 50)

        # Releasing the final reserved 30 auto-closes the closing account
        rel_tok = _runtime_token(
            pg16_rpc_env["rt_kid"], pg16_rpc_env["rt_secret"], "release",
            org_id, acct_id, bp_id, "purchased", 30, rel_idem, exp, task_id=task_id,
        )
        conn.execute(text("SET LOCAL ROLE aptlyst_app"))
        conn.execute(
            text(
                "SELECT id FROM billing_ledger.release_credits("
                ":o, :ac, :b, 'purchased', 30, :idem, :task, "
                "'google_gemini', 'gemini-2.5-flash', 'v1', :t)"
            ),
            {"o": org_id, "ac": acct_id, "b": bp_id, "idem": rel_idem, "task": task_id, "t": rel_tok},
        )
        conn.execute(text("RESET ROLE"))

        acct = conn.execute(
            text("SELECT status, reserved_credits, expired_credits FROM public.credit_accounts WHERE id = :id"),
            {"id": acct_id},
        ).one()
        assert (acct.status, acct.reserved_credits, acct.expired_credits) == ("closed", 0, 80)


def test_direct_rpc_subscription_row_lock_serializes_against_reactivation(pg16_rpc_env) -> None:
    """Two independent connections: reactivation holds FOR UPDATE, expiry waits, then fails closed."""
    engine = pg16_rpc_env["engine"]
    with engine.begin() as conn:
        org_id, sub_id, bp_id, actor_id = _seed_org_sub_period(
            conn, status="canceled", inactive_interval="10 days 2 minutes"
        )
        acct_id = _provision_and_grant_purchased(conn, pg16_rpc_env, org_id, bp_id, actor_id, 100)

    lock_acquired = threading.Event()
    release_reactivation = threading.Event()
    expiry_started = threading.Event()
    expiry_result: dict[str, object] = {}

    def reactivate_worker() -> None:
        with engine.begin() as c1:
            c1.execute(
                text("SELECT id FROM public.subscriptions WHERE id = :id FOR UPDATE"),
                {"id": sub_id},
            )
            lock_acquired.set()
            assert release_reactivation.wait(timeout=10)
            c1.execute(
                text("UPDATE public.subscriptions SET status = 'active', inactive_since = NULL WHERE id = :id"),
                {"id": sub_id},
            )

    def expiry_worker() -> None:
        assert lock_acquired.wait(timeout=10)
        expiry_started.set()
        t0 = time.monotonic()
        try:
            with engine.begin() as c2:
                _call_expire_rpc(
                    c2, pg16_rpc_env,
                    org_id=org_id, sub_id=sub_id, acct_id=acct_id, bp_id=bp_id,
                    idem=f"race-{uuid.uuid4().hex[:8]}", actor_id=actor_id,
                )
            expiry_result["status"] = "expired"
        except DBAPIError as exc:
            expiry_result["status"] = "error"
            expiry_result["message"] = str(exc)
        expiry_result["elapsed"] = time.monotonic() - t0

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_react = pool.submit(reactivate_worker)
        f_exp = pool.submit(expiry_worker)
        assert expiry_started.wait(timeout=10)
        # Hold the subscription FOR UPDATE lock briefly so expiry genuinely blocks on it
        time.sleep(0.35)
        release_reactivation.set()
        f_react.result(timeout=10)
        f_exp.result(timeout=10)

    assert expiry_result["status"] == "error"
    assert "subscription_not_inactive" in str(expiry_result["message"])
    assert float(expiry_result["elapsed"]) >= 0.25

    with engine.begin() as conn:
        acct = conn.execute(
            text("SELECT status, expired_credits FROM public.credit_accounts WHERE id = :id"),
            {"id": acct_id},
        ).one()
        assert (acct.status, acct.expired_credits) == ("active", 0)


def test_direct_rpc_cross_tenant_wrong_subscription_and_invalid_token(pg16_rpc_env) -> None:
    engine = pg16_rpc_env["engine"]
    with engine.begin() as conn:
        org_a, sub_a, bp_a, actor_a = _seed_org_sub_period(
            conn, status="canceled", inactive_interval="10 days 2 minutes"
        )
        org_b, sub_b, _, _ = _seed_org_sub_period(
            conn, status="canceled", inactive_interval="10 days 2 minutes"
        )
        acct_a = _provision_and_grant_purchased(conn, pg16_rpc_env, org_a, bp_a, actor_a, 50)

        # Wrong subscription (belongs to org_b)
        with pytest.raises(DBAPIError, match="subscription_not_found_for_organization"):
            with conn.begin_nested():
                _call_expire_rpc(
                    conn, pg16_rpc_env,
                    org_id=org_a, sub_id=sub_b, acct_id=acct_a, bp_id=bp_a,
                    idem=f"xsub-{uuid.uuid4().hex[:8]}", actor_id=actor_a,
                )

        # Cross-tenant org mismatch (org_b token against org_a account)
        with pytest.raises(DBAPIError):
            with conn.begin_nested():
                _call_expire_rpc(
                    conn, pg16_rpc_env,
                    org_id=org_b, sub_id=sub_a, acct_id=acct_a, bp_id=bp_a,
                    idem=f"xorg-{uuid.uuid4().hex[:8]}", actor_id=actor_a,
                )

        # Invalid HMAC token
        with pytest.raises(DBAPIError):
            with conn.begin_nested():
                _call_expire_rpc(
                    conn, pg16_rpc_env,
                    org_id=org_a, sub_id=sub_a, acct_id=acct_a, bp_id=bp_a,
                    idem=f"badtok-{uuid.uuid4().hex[:8]}", actor_id=actor_a,
                    token_override="v1.invalid.payload.signature",
                )


def test_direct_rpc_execute_denied_for_non_billing_roles(pg16_rpc_env) -> None:
    engine = pg16_rpc_env["engine"]
    with engine.begin() as conn:
        org_id, sub_id, bp_id, actor_id = _seed_org_sub_period(
            conn, status="canceled", inactive_interval="10 days 2 minutes"
        )
        acct_id = uuid.uuid4()

        # PUBLIC has no EXECUTE privilege
        has_public = conn.execute(
            text(
                "SELECT pg_catalog.has_function_privilege('public', :sig, 'EXECUTE')"
            ),
            {"sig": RPC_SIG},
        ).scalar_one()
        assert has_public is False

        # Runtime/Supabase roles are denied EXECUTE (SQLSTATE 42501)
        for role in ("anon", "authenticated", "service_role", "aptlyst_app"):
            with pytest.raises(DBAPIError) as exc_info:
                with conn.begin_nested():
                    conn.execute(text(f"SET LOCAL ROLE {role}"))
                    conn.execute(
                        text(
                            "SELECT * FROM billing_ledger.expire_inactive_purchased_account("
                            ":o, :s, :ac, :b, 'deny-idem', :a, 'v1.bad.bad.bad')"
                        ),
                        {"o": org_id, "s": sub_id, "ac": acct_id, "b": bp_id, "a": actor_id},
                    )
            assert _sqlstate(exc_info.value) == "42501", f"Expected 42501 for role {role}"


def test_direct_rpc_stale_expiry_after_reactivation_rejected(pg16_rpc_env) -> None:
    engine = pg16_rpc_env["engine"]
    with engine.begin() as conn:
        org_id, sub_id, bp_id, actor_id = _seed_org_sub_period(
            conn, status="active", inactive_interval=None
        )
        acct_id = _provision_and_grant_purchased(conn, pg16_rpc_env, org_id, bp_id, actor_id, 60)

        with pytest.raises(DBAPIError, match="subscription_not_inactive"):
            with conn.begin_nested():
                _call_expire_rpc(
                    conn, pg16_rpc_env,
                    org_id=org_id, sub_id=sub_id, acct_id=acct_id, bp_id=bp_id,
                    idem=f"stale-{uuid.uuid4().hex[:8]}", actor_id=actor_id,
                )
