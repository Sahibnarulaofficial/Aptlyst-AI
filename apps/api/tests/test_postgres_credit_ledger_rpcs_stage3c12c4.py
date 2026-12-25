"""Stage 3C.1.2C.4 — Isolated PostgreSQL 16 verification for migration f9a0b1c2d3e8.

Exercises the ACTUAL PostgreSQL 16 implementation of:
- Migration lifecycle: e8f9a0b1c2d7 -> f9a0b1c2d3e8 -> e8f9a0b1c2d7 -> f9a0b1c2d3e8
- pgcrypto non-public schema resolution and preservation across downgrade
- Catalog attributes (owner, SECURITY DEFINER, search_path='', RLS, 0 policies, grants)
- Effective privileges via actual SET ROLE for aptlyst_app, aptlyst_billing, anon,
  authenticated, service_role
- All 11 approved RPCs and accepted ledger/lifecycle invariants
- Adversarial HMAC token checks across runtime, admin, and read audiences
- Exact clock_timestamp()-based expiry boundaries (-6s, -5s, 0s, +65s, +66s)
- Malformed / noncanonical Base64URL inputs (LF, CRLF, padding, whitespace, tabs,
  standard + / /, invalid alphabet, illegal length, noncanonical trailing bits)
- Idempotency replay, conflict rejection, unrelated unique_violation re-raise
- Multi-session concurrency (reserve vs reserve, expire vs reserve, duplicate
  idempotent reserve, real PG16 40001 serialization conflict, real PG16 40P01 deadlock)
- Read RPC isolation, mandatory claims, pagination bounds (1..1000, 0..100000)

Runs strictly against a disposable isolated PostgreSQL 16 database.
Uses only freshly generated ephemeral test HMAC keys — never real secrets.
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import math
import secrets
import threading
import time
import uuid

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from tests.postgres_test_guard import resolve_verified_pg_engine


AUD_RUNTIME = "aptlyst-billing-runtime"
AUD_ADMIN = "aptlyst-billing-admin"
AUD_READ = "aptlyst-billing-read"

FOUNDATION_REV = "e8f9a0b1c2d7"
TARGET_REV = "f9a0b1c2d3e8"

RUNTIME_RPCS = {
    "reserve_credits",
    "consume_credits",
    "release_credits",
    "record_overrun",
}
ADMIN_RPCS = {
    "provision_credit_account",
    "grant_trial_credits",
    "grant_renewal_credits",
    "expire_credit_account",
    "reverse_ledger_entry",
}
READ_RPCS = {
    "list_credit_ledger_entries",
    "list_credit_lifecycle_events",
}
ALL_11_RPCS = RUNTIME_RPCS | ADMIN_RPCS | READ_RPCS


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_str(val: str | None) -> str:
    if val is None:
        return "-"
    return _b64u(val.encode("utf-8"))


def _sha256_hex(val: str) -> str:
    return hashlib.sha256(val.encode("utf-8")).hexdigest()


def _sign_token(
    key_id: str,
    secret: bytes,
    parts: list[str],
    *,
    payload_b64_override: str | None = None,
    mac_b64_override: str | None = None,
) -> str:
    payload_bytes = "|".join(parts).encode("utf-8")
    payload_b64 = payload_b64_override if payload_b64_override is not None else _b64u(payload_bytes)
    mac_bytes = hmac.new(secret, payload_bytes, hashlib.sha256).digest()
    mac_b64 = mac_b64_override if mac_b64_override is not None else _b64u(mac_bytes)
    return f"v1.{key_id}.{payload_b64}.{mac_b64}"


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
    task_id: uuid.UUID | None,
    provider: str,
    model: str,
    conv_ver: str,
    *,
    audience: str = AUD_RUNTIME,
) -> str:
    parts = [
        "v1",
        key_id,
        audience,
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
    ]
    return _sign_token(key_id, secret, parts)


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
    reverses_id: uuid.UUID | None,
    reason: str | None,
    actor_id: uuid.UUID,
    *,
    audience: str = AUD_ADMIN,
) -> str:
    parts = [
        "v1",
        key_id,
        audience,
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
    ]
    return _sign_token(key_id, secret, parts)


def _read_token(
    key_id: str,
    secret: bytes,
    op: str,
    org_id: uuid.UUID,
    acct_id: uuid.UUID | None,
    bp_id: uuid.UUID | None,
    pool: str | None,
    limit: int,
    offset: int,
    exp: int,
    *,
    audience: str = AUD_READ,
) -> str:
    parts = [
        "v1",
        key_id,
        audience,
        op,
        str(org_id),
        str(acct_id) if acct_id is not None else "-",
        str(bp_id) if bp_id is not None else "-",
        _b64u_str(pool) if pool is not None else "-",
        str(limit),
        str(offset),
        str(exp),
    ]
    return _sign_token(key_id, secret, parts)


def _sqlstate(exc: DBAPIError) -> str | None:
    orig = getattr(exc, "orig", None)
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


def _pg_clock_epoch(conn) -> float:
    return float(
        conn.execute(text("SELECT EXTRACT(epoch FROM pg_catalog.clock_timestamp())")).scalar_one()
    )


def _seed_org_period(conn, org_id: uuid.UUID, bp_id: uuid.UUID) -> None:
    now = datetime.now(timezone.utc)
    conn.execute(
        text("INSERT INTO public.organizations (id, name) VALUES (:id, :name)"),
        {"id": org_id, "name": f"C4 Org {org_id}"},
    )
    conn.execute(
        text(
            "INSERT INTO public.organization_billing_periods "
            "(id, organization_id, period_start, period_end, plan_tier, monthly_token_quota, is_active, is_blocked) "
            "VALUES (:id, :org_id, :ps, :pe, 'free', 100000, true, false)"
        ),
        {"id": bp_id, "org_id": org_id, "ps": now - timedelta(days=1), "pe": now + timedelta(days=30)},
    )


@pytest.fixture(scope="module")
def pg16_engine():
    engine, _, _ = resolve_verified_pg_engine()
    assert engine is not None
    with engine.connect() as conn:
        ver_num = int(conn.execute(text("SHOW server_version_num")).scalar_one())
        assert 160000 <= ver_num < 170000, f"PostgreSQL 16 required, got {ver_num}"
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def migrated_keys(pg16_engine):
    """Ensure f9a0b1c2d3e8 is applied and seed ephemeral test-only HMAC keys."""
    cfg = AlembicConfig("alembic.ini")
    alembic_command.upgrade(cfg, TARGET_REV)

    keys = {
        "rt_active": ("rt_c4_active", AUD_RUNTIME, secrets.token_bytes(32)),
        "rt_rot": ("rt_c4_rot", AUD_RUNTIME, secrets.token_bytes(32)),
        "rt_revoked": ("rt_c4_revoked", AUD_RUNTIME, secrets.token_bytes(32)),
        "rt_future": ("rt_c4_future", AUD_RUNTIME, secrets.token_bytes(32)),
        "rt_expired": ("rt_c4_expired", AUD_RUNTIME, secrets.token_bytes(32)),
        "ad_active": ("ad_c4_active", AUD_ADMIN, secrets.token_bytes(32)),
        "rd_active": ("rd_c4_active", AUD_READ, secrets.token_bytes(32)),
    }
    now = datetime.now(timezone.utc)
    with pg16_engine.begin() as conn:
        for alias, (kid, aud, secret) in keys.items():
            conn.execute(text("DELETE FROM billing_ledger.hmac_keys WHERE key_id = :k"), {"k": kid})
            if alias == "rt_revoked":
                status, nb, ex, rev = "revoked", now - timedelta(hours=1), None, now - timedelta(minutes=1)
            elif alias == "rt_rot":
                status, nb, ex, rev = "rotating", now - timedelta(hours=1), now + timedelta(hours=1), None
            elif alias == "rt_future":
                status, nb, ex, rev = "active", now + timedelta(hours=1), None, None
            elif alias == "rt_expired":
                status, nb, ex, rev = "active", now - timedelta(hours=2), now - timedelta(minutes=1), None
            else:
                status, nb, ex, rev = "active", now - timedelta(hours=1), None, None
            conn.execute(
                text(
                    "INSERT INTO billing_ledger.hmac_keys "
                    "(key_id, audience, secret_bytes, status, not_before, expires_at, revoked_at) "
                    "VALUES (:k, :a, :s, :st, :nb, :ex, :rv)"
                ),
                {"k": kid, "a": aud, "s": secret, "st": status, "nb": nb, "ex": ex, "rv": rev},
            )
    return keys


# ---------------------------------------------------------------------------
# 1. Migration lifecycle test (runs FIRST before module seeds keys)
# ---------------------------------------------------------------------------
def test_01_migration_lifecycle_upgrade_downgrade_reupgrade(pg16_engine) -> None:
    cfg = AlembicConfig("alembic.ini")
    with pg16_engine.connect() as conn:
        start_rev = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        assert start_rev == FOUNDATION_REV, f"Expected starting rev {FOUNDATION_REV}, got {start_rev}"

    # Upgrade e8f9a0b1c2d7 -> f9a0b1c2d3e8
    alembic_command.upgrade(cfg, TARGET_REV)
    with pg16_engine.connect() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == TARGET_REV
        assert conn.execute(text("SELECT to_regclass('billing_ledger.hmac_keys')")).scalar_one() is not None
        ext_schema = conn.execute(
            text(
                "SELECT n.nspname FROM pg_catalog.pg_extension e "
                "JOIN pg_catalog.pg_namespace n ON n.oid = e.extnamespace "
                "WHERE e.extname = 'pgcrypto'"
            )
        ).scalar_one()
        assert ext_schema != "public", f"Expected pgcrypto outside public, got {ext_schema}"
        key_count = conn.execute(text("SELECT count(*) FROM billing_ledger.hmac_keys")).scalar_one()
        assert key_count == 0, "Migration must not seed any HMAC keys"
        fn_names = {
            r[0]
            for r in conn.execute(
                text(
                    "SELECT p.proname FROM pg_catalog.pg_proc p "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
                    "WHERE n.nspname = 'billing_ledger'"
                )
            ).all()
        }
        assert ALL_11_RPCS.issubset(fn_names), f"Missing RPCs: {ALL_11_RPCS - fn_names}"

    # Downgrade f9a0b1c2d3e8 -> e8f9a0b1c2d7
    alembic_command.downgrade(cfg, FOUNDATION_REV)
    with pg16_engine.connect() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == FOUNDATION_REV
        assert conn.execute(text("SELECT to_regclass('billing_ledger.hmac_keys')")).scalar_one() is None
        # Foundation objects, schema, pgcrypto, and roles MUST remain intact
        assert conn.execute(text("SELECT to_regclass('public.credit_accounts')")).scalar_one() is not None
        assert conn.execute(text("SELECT to_regclass('public.credit_ledger_entries')")).scalar_one() is not None
        assert conn.execute(text("SELECT to_regclass('public.credit_account_lifecycle_events')")).scalar_one() is not None
        assert conn.execute(text("SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = 'billing_ledger'")).scalar_one() == 1
        assert conn.execute(text("SELECT 1 FROM pg_catalog.pg_extension WHERE extname = 'pgcrypto'")).scalar_one() == 1
        remaining_rpcs = {
            r[0]
            for r in conn.execute(
                text(
                    "SELECT p.proname FROM pg_catalog.pg_proc p "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
                    "WHERE n.nspname = 'billing_ledger'"
                )
            ).all()
        }
        assert ALL_11_RPCS.isdisjoint(remaining_rpcs), f"Leftover RPCs after downgrade: {ALL_11_RPCS & remaining_rpcs}"
        # Schema USAGE must be revoked on downgrade
        assert conn.execute(text("SELECT pg_catalog.has_schema_privilege('aptlyst_app', 'billing_ledger', 'USAGE')")).scalar_one() is False
        assert conn.execute(text("SELECT pg_catalog.has_schema_privilege('aptlyst_billing', 'billing_ledger', 'USAGE')")).scalar_one() is False

    # Re-upgrade e8f9a0b1c2d7 -> f9a0b1c2d3e8
    alembic_command.upgrade(cfg, TARGET_REV)
    with pg16_engine.connect() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == TARGET_REV
        assert conn.execute(text("SELECT to_regclass('billing_ledger.hmac_keys')")).scalar_one() is not None


# ---------------------------------------------------------------------------
# 2. Catalog, ownership, search_path, RLS, and effective SET ROLE checks
# ---------------------------------------------------------------------------
def test_02_catalog_security_and_effective_privileges(pg16_engine, migrated_keys) -> None:
    with pg16_engine.connect() as conn:
        # Every function in billing_ledger must be owned by aptlyst_migrator, SECURITY DEFINER, search_path=''
        fns = conn.execute(
            text(
                "SELECT p.oid, p.proname, pg_catalog.pg_get_function_identity_arguments(p.oid) AS args, "
                "       pg_catalog.pg_get_userbyid(p.proowner) AS owner, p.prosecdef, p.proconfig "
                "FROM pg_catalog.pg_proc p "
                "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
                "WHERE n.nspname = 'billing_ledger' "
                "ORDER BY p.proname"
            )
        ).all()
        assert len(fns) >= 26  # 11 RPCs + 5 trigger fns (3 foundation + 2 C.2) + internal helpers
        for fn in fns:
            assert fn.owner == "aptlyst_migrator", f"{fn.proname} owner={fn.owner}"
            assert fn.prosecdef is True, f"{fn.proname} not SECURITY DEFINER"
            assert fn.proconfig is not None and any(
                cfg.replace('"', "").replace(" ", "") == "search_path=" for cfg in fn.proconfig
            ), f"{fn.proname} bad proconfig={fn.proconfig}"

        # Exact EXECUTE privilege matrix via has_function_privilege(role, oid, 'EXECUTE')
        for fn in fns:
            sig = f"billing_ledger.{fn.proname}({fn.args})"
            for bad_role in ("anon", "authenticated", "service_role"):
                assert conn.execute(
                    text("SELECT pg_catalog.has_function_privilege(:r, :o, 'EXECUTE')"),
                    {"r": bad_role, "o": fn.oid},
                ).scalar_one() is False, f"{bad_role} unexpectedly has EXECUTE on {sig}"

            app_exec = conn.execute(
                text("SELECT pg_catalog.has_function_privilege('aptlyst_app', :o, 'EXECUTE')"),
                {"o": fn.oid},
            ).scalar_one()
            bill_exec = conn.execute(
                text("SELECT pg_catalog.has_function_privilege('aptlyst_billing', :o, 'EXECUTE')"),
                {"o": fn.oid},
            ).scalar_one()
            if fn.proname in RUNTIME_RPCS:
                assert app_exec is True and bill_exec is False, f"Bad grants on {sig}"
            elif fn.proname in ADMIN_RPCS:
                assert app_exec is False and bill_exec is True, f"Bad grants on {sig}"
            elif fn.proname in READ_RPCS:
                assert app_exec is True and bill_exec is True, f"Bad grants on {sig}"
            else:
                assert app_exec is False and bill_exec is False, f"Internal fn exposed: {sig}"

        # Schema USAGE
        assert conn.execute(text("SELECT pg_catalog.has_schema_privilege('aptlyst_app', 'billing_ledger', 'USAGE')")).scalar_one() is True
        assert conn.execute(text("SELECT pg_catalog.has_schema_privilege('aptlyst_billing', 'billing_ledger', 'USAGE')")).scalar_one() is True
        for bad_role in ("anon", "authenticated", "service_role"):
            assert conn.execute(
                text("SELECT pg_catalog.has_schema_privilege(:r, 'billing_ledger', 'USAGE')"),
                {"r": bad_role},
            ).scalar_one() is False

        # RLS enabled + 0 policies on all 4 protected tables
        rls = conn.execute(
            text(
                "SELECT n.nspname, c.relname, c.relrowsecurity "
                "FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "WHERE (n.nspname = 'public' AND c.relname IN ('credit_accounts', 'credit_ledger_entries', 'credit_account_lifecycle_events')) "
                "   OR (n.nspname = 'billing_ledger' AND c.relname = 'hmac_keys')"
            )
        ).all()
        assert len(rls) == 4 and all(r.relrowsecurity is True for r in rls)
        pol_count = conn.execute(
            text(
                "SELECT count(*) FROM pg_catalog.pg_policies "
                "WHERE (schemaname = 'public' AND tablename IN ('credit_accounts', 'credit_ledger_entries', 'credit_account_lifecycle_events')) "
                "   OR (schemaname = 'billing_ledger' AND tablename = 'hmac_keys')"
            )
        ).scalar_one()
        assert pol_count == 0

        # Actual SET ROLE runtime rejection proofs (not just GRANT inspection)
        for role in ("aptlyst_app", "aptlyst_billing", "anon", "authenticated", "service_role"):
            for tbl in (
                "billing_ledger.hmac_keys",
                "public.credit_accounts",
                "public.credit_ledger_entries",
                "public.credit_account_lifecycle_events",
            ):
                sp = conn.begin_nested()
                try:
                    conn.execute(text(f"SET LOCAL ROLE {role}"))
                    with pytest.raises(DBAPIError) as exc:
                        conn.execute(text(f"SELECT 1 FROM {tbl} LIMIT 1"))
                    assert _sqlstate(exc.value) == "42501", f"{role} reading {tbl} raised {_sqlstate(exc.value)}"
                finally:
                    sp.rollback()


# ---------------------------------------------------------------------------
# 3. HMAC adversarial tests, exact expiry boundaries, and malformed Base64URL
# ---------------------------------------------------------------------------
def test_03_hmac_adversarial_and_expiry_boundaries(pg16_engine, migrated_keys) -> None:
    org_id, bp_id, actor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    pool = "managed_trial"
    rt_kid, _, rt_sec = migrated_keys["rt_active"]
    rt_rot_kid, _, rt_rot_sec = migrated_keys["rt_rot"]
    rt_rev_kid, _, rt_rev_sec = migrated_keys["rt_revoked"]
    rt_fut_kid, _, rt_fut_sec = migrated_keys["rt_future"]
    rt_exp_kid, _, rt_exp_sec = migrated_keys["rt_expired"]
    ad_kid, _, ad_sec = migrated_keys["ad_active"]
    rd_kid, _, rd_sec = migrated_keys["rd_active"]

    with pg16_engine.begin() as conn:
        _seed_org_period(conn, org_id, bp_id)
        now_exp = int(_pg_clock_epoch(conn)) + 30
        conn.execute(text("SET LOCAL ROLE aptlyst_billing"))
        prov_tok = _admin_token(ad_kid, ad_sec, "provision", org_id, None, bp_id, pool, None, "adv-prov", now_exp, None, None, actor_id)
        acct_id = conn.execute(
            text(
                "SELECT id FROM billing_ledger.provision_credit_account(:o, :b, :p, :i, :a, :t)"
            ),
            {"o": org_id, "b": bp_id, "p": pool, "i": "adv-prov", "a": actor_id, "t": prov_tok},
        ).scalar_one()
        gt_tok = _admin_token(ad_kid, ad_sec, "trial_grant", org_id, acct_id, bp_id, pool, 1000, "adv-gt", now_exp, None, "seed", actor_id)
        conn.execute(
            text(
                "SELECT id FROM billing_ledger.grant_trial_credits(:o, :ac, :b, :p, :am, :i, :r, :a, :t)"
            ),
            {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "am": 1000, "i": "adv-gt", "r": "seed", "a": actor_id, "t": gt_tok},
        )
        conn.execute(text("RESET ROLE"))

        def _try_runtime(tok: str, *, idem: str, amt: int = 1, op: str = "reserve", fn: str = "reserve_credits"):
            sp = conn.begin_nested()
            try:
                conn.execute(text("SET LOCAL ROLE aptlyst_app"))
                conn.execute(
                    text(
                        f"SELECT id FROM billing_ledger.{fn}(:o, :ac, :b, :p, :am, :i, :tk, :pr, :md, :cv, :t)"
                    ),
                    {
                        "o": org_id, "ac": acct_id, "b": bp_id, "p": pool,
                        "am": amt, "i": idem, "tk": None, "pr": "groq", "md": "m1", "cv": "v1", "t": tok,
                    },
                )
                sp.commit()
                return True, None
            except DBAPIError as exc:
                sp.rollback()
                return False, str(exc)

        # Rotating key succeeds
        ok, err = _try_runtime(
            _runtime_token(rt_rot_kid, rt_rot_sec, "reserve", org_id, acct_id, bp_id, pool, 1, "adv-rot", int(_pg_clock_epoch(conn)) + 30, None, "groq", "m1", "v1"),
            idem="adv-rot",
        )
        assert ok, f"Rotating key failed: {err}"

        # Wrong audience / wrong op / revoked / future / expired / unknown key / tampered MAC / bad args
        bad_cases = [
            ("wrong_audience", _runtime_token(ad_kid, ad_sec, "reserve", org_id, acct_id, bp_id, pool, 1, "b1", int(_pg_clock_epoch(conn)) + 30, None, "groq", "m1", "v1", audience=AUD_ADMIN), "b1"),
            ("wrong_op", _runtime_token(rt_kid, rt_sec, "consume", org_id, acct_id, bp_id, pool, 1, "b2", int(_pg_clock_epoch(conn)) + 30, None, "groq", "m1", "v1"), "b2"),
            ("revoked_key", _runtime_token(rt_rev_kid, rt_rev_sec, "reserve", org_id, acct_id, bp_id, pool, 1, "b3", int(_pg_clock_epoch(conn)) + 30, None, "groq", "m1", "v1"), "b3"),
            ("future_key", _runtime_token(rt_fut_kid, rt_fut_sec, "reserve", org_id, acct_id, bp_id, pool, 1, "b4", int(_pg_clock_epoch(conn)) + 30, None, "groq", "m1", "v1"), "b4"),
            ("expired_key", _runtime_token(rt_exp_kid, rt_exp_sec, "reserve", org_id, acct_id, bp_id, pool, 1, "b5", int(_pg_clock_epoch(conn)) + 30, None, "groq", "m1", "v1"), "b5"),
            ("unknown_key", _runtime_token("no_such_key", rt_sec, "reserve", org_id, acct_id, bp_id, pool, 1, "b6", int(_pg_clock_epoch(conn)) + 30, None, "groq", "m1", "v1"), "b6"),
            ("tampered_mac", _sign_token(rt_kid, rt_sec, ["v1", rt_kid, AUD_RUNTIME, "reserve", str(org_id), str(acct_id), str(bp_id), _b64u_str(pool), "1", _b64u_str("b7"), str(int(_pg_clock_epoch(conn)) + 30), "-", _b64u_str("groq"), _b64u_str("m1"), _b64u_str("v1")], mac_b64_override=_b64u(b"\x00" * 32)), "b7"),
            ("wrong_amount", _runtime_token(rt_kid, rt_sec, "reserve", org_id, acct_id, bp_id, pool, 2, "b8", int(_pg_clock_epoch(conn)) + 30, None, "groq", "m1", "v1"), "b8"),
            ("empty_tok", "", "b9"),
            ("null_tok", None, "b10"),
        ]
        for label, tok, idem in bad_cases:
            ok, _ = _try_runtime(tok, idem=idem)
            assert not ok, f"Expected rejection for {label}"

        # Exact expiry boundaries against real PostgreSQL clock_timestamp()
        # Helper to test exact offset and record actual DB clock_timestamp
        def _test_exp(exp_val: int, label: str) -> tuple[bool, float]:
            t_before = _pg_clock_epoch(conn)
            tok = _runtime_token(rt_kid, rt_sec, "reserve", org_id, acct_id, bp_id, pool, 1, label, exp_val, None, "groq", "m1", "v1")
            ok_res, err_res = _try_runtime(tok, idem=label)
            print(f"EXP_BOUNDARY {label}: exp={exp_val} clock_before={t_before:.6f} delta={exp_val - t_before:.6f} ok={ok_res} err={err_res}")
            return ok_res, t_before

        t0 = _pg_clock_epoch(conn)
        ok_m6, _ = _test_exp(math.floor(t0) - 6, "exp-m6")
        assert not ok_m6, "exp = now - 6s must be rejected"

        t0 = _pg_clock_epoch(conn)
        exp_m5 = math.ceil(t0) - 5
        ok_m5, tb = _test_exp(exp_m5, "exp-m5")
        ta = _pg_clock_epoch(conn)
        if exp_m5 >= ta - 5.0:
            assert ok_m5, f"exp-m5 should have been accepted (exp={exp_m5}, ta={ta:.6f})"
        elif exp_m5 < tb - 5.0:
            assert not ok_m5, f"exp-m5 should have been rejected (exp={exp_m5}, tb={tb:.6f})"

        t0 = _pg_clock_epoch(conn)
        ok_0, _ = _test_exp(math.ceil(t0), "exp-0")
        assert ok_0, "exp = now must be accepted"

        t0 = _pg_clock_epoch(conn)
        ok_p65, _ = _test_exp(math.floor(t0) + 65, "exp-p65")
        assert ok_p65, "exp = now + 65s must be accepted"

        t0 = _pg_clock_epoch(conn)
        ok_p66, _ = _test_exp(math.ceil(t0) + 66, "exp-p66")
        assert not ok_p66, "exp = now + 66s must be rejected"

        # Malformed / noncanonical Base64URL inputs
        valid_payload = _b64u(
            "|".join([
                "v1", rt_kid, AUD_RUNTIME, "reserve", str(org_id), str(acct_id), str(bp_id),
                _b64u_str(pool), "1", _b64u_str("b64-test"), str(int(_pg_clock_epoch(conn)) + 30),
                "-", _b64u_str("groq"), _b64u_str("m1"), _b64u_str("v1"),
            ]).encode("utf-8")
        )
        valid_mac = _b64u(hmac.new(rt_sec, base64.urlsafe_b64decode(valid_payload + "=" * ((4 - len(valid_payload) % 4) % 4)), hashlib.sha256).digest())
        malformed_b64_cases = [
            ("embedded_lf", f"v1.{rt_kid}.{valid_payload[:10]}\n{valid_payload[10:]}.{valid_mac}"),
            ("embedded_crlf", f"v1.{rt_kid}.{valid_payload[:10]}\r\n{valid_payload[10:]}.{valid_mac}"),
            ("padding", f"v1.{rt_kid}.{valid_payload}.{valid_mac}="),
            ("leading_ws", f" v1.{rt_kid}.{valid_payload}.{valid_mac}"),
            ("trailing_ws", f"v1.{rt_kid}.{valid_payload}.{valid_mac} "),
            ("tab", f"v1.{rt_kid}.{valid_payload}\t.{valid_mac}"),
            ("std_plus", f"v1.{rt_kid}.{valid_payload}.{valid_mac[:-1]}+"),
            ("std_slash", f"v1.{rt_kid}.{valid_payload}.{valid_mac[:-1]}/"),
            ("invalid_char", f"v1.{rt_kid}.{valid_payload}.{valid_mac[:-1]}!"),
            ("illegal_len", f"v1.{rt_kid}.a.{valid_mac}"),
            # Noncanonical trailing bits in MAC (last char 'B' has nonzero unused bit for 32-byte digest)
            ("noncanonical_bits", f"v1.{rt_kid}.{valid_payload}.{valid_mac[:-1]}B"),
        ]
        for label, bad_tok in malformed_b64_cases:
            ok, _ = _try_runtime(bad_tok, idem="b64-test")
            assert not ok, f"Malformed Base64URL case {label} was not rejected"

        # Read RPC rejects cross-tenant, NULL identity claims, and out-of-range pagination (no clamping)
        bad_read_cases = [
            ("null_acct", None, bp_id, pool, 10, 0),
            ("null_period", acct_id, None, pool, 10, 0),
            ("null_pool", acct_id, bp_id, None, 10, 0),
            ("limit_0", acct_id, bp_id, pool, 0, 0),
            ("limit_1001", acct_id, bp_id, pool, 1001, 0),
            ("offset_neg", acct_id, bp_id, pool, 10, -1),
            ("offset_100001", acct_id, bp_id, pool, 10, 100001),
        ]
        for label, ac, bp, pl, lim, off in bad_read_cases:
            sp = conn.begin_nested()
            try:
                tok = _read_token(rd_kid, rd_sec, "list_ledger", org_id, ac, bp, pl, lim, off, int(_pg_clock_epoch(conn)) + 30)
                conn.execute(text("SET LOCAL ROLE aptlyst_app"))
                with pytest.raises(DBAPIError):
                    conn.execute(
                        text("SELECT * FROM billing_ledger.list_credit_ledger_entries(:o, :ac, :b, :p, :l, :of, :t)"),
                        {"o": org_id, "ac": ac, "b": bp, "p": pl, "l": lim, "of": off, "t": tok},
                    ).all()
            finally:
                sp.rollback()


# ---------------------------------------------------------------------------
# 4. Full lifecycle, invariants, idempotency, and reversal semantics
# ---------------------------------------------------------------------------
def test_04_all_11_rpcs_lifecycle_invariants_and_idempotency(pg16_engine, migrated_keys) -> None:
    org_id, bp_id, other_org_id, actor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    pool = "managed_trial"
    rt_kid, _, rt_sec = migrated_keys["rt_active"]
    ad_kid, _, ad_sec = migrated_keys["ad_active"]
    rd_kid, _, rd_sec = migrated_keys["rd_active"]

    with pg16_engine.begin() as conn:
        _seed_org_period(conn, org_id, bp_id)
        conn.execute(text("INSERT INTO public.organizations (id, name) VALUES (:id, 'Other Org')"), {"id": other_org_id})
        exp = int(_pg_clock_epoch(conn)) + 45

        # Provision rejects mismatched org/period
        sp = conn.begin_nested()
        try:
            bad_tok = _admin_token(ad_kid, ad_sec, "provision", other_org_id, None, bp_id, pool, None, "bad-prov", exp, None, None, actor_id)
            conn.execute(text("SET LOCAL ROLE aptlyst_billing"))
            with pytest.raises(DBAPIError):
                conn.execute(
                    text("SELECT * FROM billing_ledger.provision_credit_account(:o, :b, :p, :i, :a, :t)"),
                    {"o": other_org_id, "b": bp_id, "p": pool, "i": "bad-prov", "a": actor_id, "t": bad_tok},
                )
        finally:
            sp.rollback()

        # Provision valid zero-balance account + replay
        conn.execute(text("SET LOCAL ROLE aptlyst_billing"))
        task_id = uuid.uuid4()
        ptok = _admin_token(ad_kid, ad_sec, "provision", org_id, None, bp_id, pool, None, "lc-prov2", exp, None, None, actor_id)
        acct = conn.execute(
            text("SELECT id, granted_credits, status FROM billing_ledger.provision_credit_account(:o, :b, :p, :i, :a, :t)"),
            {"o": org_id, "b": bp_id, "p": pool, "i": "lc-prov2", "a": actor_id, "t": ptok},
        ).one()
        acct_id = acct.id
        assert acct.granted_credits == 0 and acct.status == "active"
        # Exact replay returns same account
        acct_replay = conn.execute(
            text("SELECT id FROM billing_ledger.provision_credit_account(:o, :b, :p, :i, :a, :t)"),
            {"o": org_id, "b": bp_id, "p": pool, "i": "lc-prov2", "a": actor_id, "t": ptok},
        ).scalar_one()
        assert acct_replay == acct_id

        # Trial grant (100) + renewal grant (50)
        gt_id = conn.execute(
            text("SELECT id FROM billing_ledger.grant_trial_credits(:o, :ac, :b, :p, 100, 'lc-gt2', 'trial', :a, :t)"),
            {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "a": actor_id,
             "t": _admin_token(ad_kid, ad_sec, "trial_grant", org_id, acct_id, bp_id, pool, 100, "lc-gt2", exp, None, "trial", actor_id)},
        ).scalar_one()
        gr_id = conn.execute(
            text("SELECT id FROM billing_ledger.grant_renewal_credits(:o, :ac, :b, :p, 50, 'lc-gr2', 'renew', :a, :t)"),
            {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "a": actor_id,
             "t": _admin_token(ad_kid, ad_sec, "renewal_grant", org_id, acct_id, bp_id, pool, 50, "lc-gr2", exp, None, "renew", actor_id)},
        ).scalar_one()

        conn.execute(text("SET LOCAL ROLE aptlyst_app"))
        res_tok = _runtime_token(rt_kid, rt_sec, "reserve", org_id, acct_id, bp_id, pool, 60, "lc-res2", exp, task_id, "groq", "m1", "v1")
        res_id = conn.execute(
            text("SELECT id FROM billing_ledger.reserve_credits(:o, :ac, :b, :p, 60, 'lc-res2', :tk, 'groq', 'm1', 'v1', :t)"),
            {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "tk": task_id, "t": res_tok},
        ).scalar_one()
        # Replay returns exact same row
        assert conn.execute(
            text("SELECT id FROM billing_ledger.reserve_credits(:o, :ac, :b, :p, 60, 'lc-res2', :tk, 'groq', 'm1', 'v1', :t)"),
            {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "tk": task_id, "t": res_tok},
        ).scalar_one() == res_id

        # Consume 20
        cons_id = conn.execute(
            text("SELECT id FROM billing_ledger.consume_credits(:o, :ac, :b, :p, 20, 'lc-cons2', :tk, 'groq', 'm1', 'v1', :t)"),
            {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "tk": task_id,
             "t": _runtime_token(rt_kid, rt_sec, "consume", org_id, acct_id, bp_id, pool, 20, "lc-cons2", exp, task_id, "groq", "m1", "v1")},
        ).scalar_one()
        # Release 10 (active -> entry_type = 'release')
        rel_type = conn.execute(
            text("SELECT entry_type FROM billing_ledger.release_credits(:o, :ac, :b, :p, 10, 'lc-rel2', :tk, 'groq', 'm1', 'v1', :t)"),
            {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "tk": task_id,
             "t": _runtime_token(rt_kid, rt_sec, "release", org_id, acct_id, bp_id, pool, 10, "lc-rel2", exp, task_id, "groq", "m1", "v1")},
        ).scalar_one()
        assert rel_type == "release"
        # Overrun 7 (absorbed_overrun_credits only)
        conn.execute(
            text("SELECT id FROM billing_ledger.record_overrun(:o, :ac, :b, :p, 7, 'lc-ovr2', :tk, 'groq', 'm1', 'v1', :t)"),
            {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "tk": task_id,
             "t": _runtime_token(rt_kid, rt_sec, "overrun", org_id, acct_id, bp_id, pool, 7, "lc-ovr2", exp, task_id, "groq", "m1", "v1")},
        )

        # Grant reversal of renewal_grant (50) succeeds (available=100 >= 50)
        conn.execute(text("SET LOCAL ROLE aptlyst_billing"))
        rev_tok = _admin_token(ad_kid, ad_sec, "reversal", org_id, acct_id, bp_id, pool, None, "lc-rev-gr", exp, gr_id, "refund", actor_id)
        rev_amt = conn.execute(
            text("SELECT amount_credits FROM billing_ledger.reverse_ledger_entry(:o, :ac, :b, :p, :rv, 'lc-rev-gr', 'refund', :a, :t)"),
            {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "rv": gr_id, "a": actor_id, "t": rev_tok},
        ).scalar_one()
        assert rev_amt == 50

        # Double reversal rejected (uq_credit_ledger_single_reversal re-raised, NOT masked as replay)
        sp = conn.begin_nested()
        try:
            rev2_tok = _admin_token(ad_kid, ad_sec, "reversal", org_id, acct_id, bp_id, pool, None, "lc-rev-dup", exp, gr_id, "dup", actor_id)
            with pytest.raises(DBAPIError) as exc:
                conn.execute(
                    text("SELECT id FROM billing_ledger.reverse_ledger_entry(:o, :ac, :b, :p, :rv, 'lc-rev-dup', 'dup', :a, :t)"),
                    {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "rv": gr_id, "a": actor_id, "t": rev2_tok},
                )
            assert _sqlstate(exc.value) == "23505"
        finally:
            sp.rollback()

        # Reversal replay with conflicting reverses_entry_id rejected
        sp = conn.begin_nested()
        try:
            bad_rev_tok = _admin_token(ad_kid, ad_sec, "reversal", org_id, acct_id, bp_id, pool, None, "lc-rev-gr", exp, gt_id, "refund", actor_id)
            with pytest.raises(DBAPIError):
                conn.execute(
                    text("SELECT id FROM billing_ledger.reverse_ledger_entry(:o, :ac, :b, :p, :rv, 'lc-rev-gr', 'refund', :a, :t)"),
                    {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "rv": gt_id, "a": actor_id, "t": bad_rev_tok},
                )
        finally:
            sp.rollback()

        # Expire account with reserved=30, available=50 -> expired_to_closing, expired_amount=50
        exp_tok = _admin_token(ad_kid, ad_sec, "expiry", org_id, acct_id, bp_id, pool, None, "lc-exp", exp, None, None, actor_id)
        ev = conn.execute(
            text("SELECT event_type, new_status, expired_amount, ledger_entry_id FROM billing_ledger.expire_credit_account(:o, :ac, :b, :p, 'lc-exp', :a, :t)"),
            {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "a": actor_id, "t": exp_tok},
        ).one()
        assert (ev.event_type, ev.new_status, ev.expired_amount) == ("expired_to_closing", "closing", 50)
        assert ev.ledger_entry_id is not None

        # Consume reversal on closing account fails closed via ck_credit_accounts_non_active_zero_available
        sp = conn.begin_nested()
        try:
            cr_tok = _admin_token(ad_kid, ad_sec, "reversal", org_id, acct_id, bp_id, pool, None, "lc-rev-cons", exp, cons_id, "adj", actor_id)
            with pytest.raises(DBAPIError) as exc:
                conn.execute(
                    text("SELECT id FROM billing_ledger.reverse_ledger_entry(:o, :ac, :b, :p, :rv, 'lc-rev-cons', 'adj', :a, :t)"),
                    {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "rv": cons_id, "a": actor_id, "t": cr_tok},
                )
            assert _sqlstate(exc.value) == "23514"
        finally:
            sp.rollback()

        # Final release of 30 on closing account -> release_and_expire + auto-closes account
        conn.execute(text("SET LOCAL ROLE aptlyst_app"))
        fin_type = conn.execute(
            text("SELECT entry_type FROM billing_ledger.release_credits(:o, :ac, :b, :p, 30, 'lc-fin', :tk, 'groq', 'm1', 'v1', :t)"),
            {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "tk": task_id,
             "t": _runtime_token(rt_kid, rt_sec, "release", org_id, acct_id, bp_id, pool, 30, "lc-fin", exp, task_id, "groq", "m1", "v1")},
        ).scalar_one()
        assert fin_type == "release_and_expire"

        # Verify read RPCs (exact multiset + deterministic ordering by created_at ASC, id ASC)
        rd_l = _read_token(rd_kid, rd_sec, "list_ledger", org_id, acct_id, bp_id, pool, 50, 0, exp)
        ledger_rows = conn.execute(
            text("SELECT id, created_at, entry_type, amount_credits FROM billing_ledger.list_credit_ledger_entries(:o, :ac, :b, :p, 50, 0, :t)"),
            {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "t": rd_l},
        ).all()
        assert sorted(r.entry_type for r in ledger_rows) == sorted([
            "trial_grant", "renewal_grant", "reserve", "consume", "release",
            "overrun", "reversal", "expiry", "release_and_expire",
        ])
        keys_ledger = [(r.created_at, r.id) for r in ledger_rows]
        assert keys_ledger == sorted(keys_ledger)
        ledger_rows_repeat = conn.execute(
            text("SELECT id, created_at, entry_type, amount_credits FROM billing_ledger.list_credit_ledger_entries(:o, :ac, :b, :p, 50, 0, :t)"),
            {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "t": rd_l},
        ).all()
        assert [r.id for r in ledger_rows_repeat] == [r.id for r in ledger_rows]

        rd_ev = _read_token(rd_kid, rd_sec, "list_lifecycle", org_id, acct_id, bp_id, pool, 50, 0, exp)
        ev_rows = conn.execute(
            text("SELECT id, created_at, event_type, new_status, expired_amount FROM billing_ledger.list_credit_lifecycle_events(:o, :ac, :b, :p, 50, 0, :t)"),
            {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "t": rd_ev},
        ).all()
        assert sorted((r.event_type, r.new_status, r.expired_amount) for r in ev_rows) == sorted([
            ("provisioned", "active", 0),
            ("expired_to_closing", "closing", 50),
            ("closed_on_final_settlement", "closed", 0),
        ])
        keys_ev = [(r.created_at, r.id) for r in ev_rows]
        assert keys_ev == sorted(keys_ev)

        conn.execute(text("RESET ROLE"))
        acct_final = conn.execute(
            text("SELECT status, granted_credits, consumed_credits, reserved_credits, expired_credits, absorbed_overrun_credits FROM public.credit_accounts WHERE id = :id"),
            {"id": acct_id},
        ).one()
        assert (
            acct_final.status,
            acct_final.granted_credits,
            acct_final.consumed_credits,
            acct_final.reserved_credits,
            acct_final.expired_credits,
            acct_final.absorbed_overrun_credits,
        ) == ("closed", 100, 20, 0, 80, 7)

        # Force deferred constraint check before commit
        conn.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))


# ---------------------------------------------------------------------------
# 5. Zero-balance expiry creates lifecycle row only (no financial entry)
# ---------------------------------------------------------------------------
def test_05_zero_balance_expiry_has_no_ledger_entry(pg16_engine, migrated_keys) -> None:
    org_id, bp_id, actor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    pool = "managed_trial"
    ad_kid, _, ad_sec = migrated_keys["ad_active"]
    with pg16_engine.begin() as conn:
        _seed_org_period(conn, org_id, bp_id)
        exp = int(_pg_clock_epoch(conn)) + 45
        conn.execute(text("SET LOCAL ROLE aptlyst_billing"))
        acct_id = conn.execute(
            text("SELECT id FROM billing_ledger.provision_credit_account(:o, :b, :p, 'zb-prov', :a, :t)"),
            {"o": org_id, "b": bp_id, "p": pool, "a": actor_id,
             "t": _admin_token(ad_kid, ad_sec, "provision", org_id, None, bp_id, pool, None, "zb-prov", exp, None, None, actor_id)},
        ).scalar_one()
        ev = conn.execute(
            text("SELECT event_type, new_status, expired_amount, ledger_entry_id FROM billing_ledger.expire_credit_account(:o, :ac, :b, :p, 'zb-exp', :a, :t)"),
            {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "a": actor_id,
             "t": _admin_token(ad_kid, ad_sec, "expiry", org_id, acct_id, bp_id, pool, None, "zb-exp", exp, None, None, actor_id)},
        ).one()
        assert (ev.event_type, ev.new_status, ev.expired_amount, ev.ledger_entry_id) == (
            "expired_to_closed", "closed", 0, None,
        )


# ---------------------------------------------------------------------------
# 6. Multi-session concurrency: reserve vs reserve, expire vs reserve,
#    duplicate idempotency key, real 40001 and real 40P01
# ---------------------------------------------------------------------------
def test_06_multi_session_concurrency_and_lock_behavior(pg16_engine, migrated_keys) -> None:
    org_id, bp_id, actor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    pool = "managed_trial"
    rt_kid, _, rt_sec = migrated_keys["rt_active"]
    ad_kid, _, ad_sec = migrated_keys["ad_active"]

    with pg16_engine.begin() as conn:
        _seed_org_period(conn, org_id, bp_id)
        exp = int(_pg_clock_epoch(conn)) + 45
        conn.execute(text("SET LOCAL ROLE aptlyst_billing"))
        acct_id = conn.execute(
            text("SELECT id FROM billing_ledger.provision_credit_account(:o, :b, :p, 'cc-prov', :a, :t)"),
            {"o": org_id, "b": bp_id, "p": pool, "a": actor_id,
             "t": _admin_token(ad_kid, ad_sec, "provision", org_id, None, bp_id, pool, None, "cc-prov", exp, None, None, actor_id)},
        ).scalar_one()
        conn.execute(
            text("SELECT id FROM billing_ledger.grant_trial_credits(:o, :ac, :b, :p, 100, 'cc-gt', 'seed', :a, :t)"),
            {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "a": actor_id,
             "t": _admin_token(ad_kid, ad_sec, "trial_grant", org_id, acct_id, bp_id, pool, 100, "cc-gt", exp, None, "seed", actor_id)},
        )

    # 6a. Two concurrent sessions each reserving 60 from available=100 -> exactly one wins
    barrier = threading.Barrier(2)

    def _reserve_worker(idx: int) -> bool:
        try:
            with pg16_engine.begin() as wconn:
                wconn.execute(text("SET LOCAL ROLE aptlyst_app"))
                exp_w = int(_pg_clock_epoch(wconn)) + 30
                idem = f"cc-res-{idx}"
                tok = _runtime_token(rt_kid, rt_sec, "reserve", org_id, acct_id, bp_id, pool, 60, idem, exp_w, None, "groq", "m1", "v1")
                barrier.wait(timeout=5)
                wconn.execute(
                    text("SELECT id FROM billing_ledger.reserve_credits(:o, :ac, :b, :p, 60, :i, NULL, 'groq', 'm1', 'v1', :t)"),
                    {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "i": idem, "t": tok},
                )
            return True
        except DBAPIError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool_exec:
        results = list(pool_exec.map(_reserve_worker, [1, 2]))
    assert sorted(results) == [False, True], f"Expected exactly 1 winner, got {results}"

    # 6b. Two concurrent sessions issuing the exact same idempotency key -> same ledger row id
    barrier2 = threading.Barrier(2)

    def _dup_idem_worker(_: int) -> uuid.UUID:
        with pg16_engine.begin() as wconn:
            wconn.execute(text("SET LOCAL ROLE aptlyst_app"))
            exp_w = int(_pg_clock_epoch(wconn)) + 30
            tok = _runtime_token(rt_kid, rt_sec, "reserve", org_id, acct_id, bp_id, pool, 10, "cc-dup-idem", exp_w, None, "groq", "m1", "v1")
            barrier2.wait(timeout=5)
            return wconn.execute(
                text("SELECT id FROM billing_ledger.reserve_credits(:o, :ac, :b, :p, 10, 'cc-dup-idem', NULL, 'groq', 'm1', 'v1', :t)"),
                {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "t": tok},
            ).scalar_one()

    with ThreadPoolExecutor(max_workers=2) as pool_exec:
        ids = list(pool_exec.map(_dup_idem_worker, [1, 2]))
    assert ids[0] == ids[1], f"Duplicate idempotent replay produced different rows: {ids}"

    # 6c. Concurrent expire vs reserve (remaining available=30, reserved=70)
    barrier3 = threading.Barrier(2)

    def _expire_worker() -> str:
        try:
            with pg16_engine.begin() as wconn:
                wconn.execute(text("SET LOCAL ROLE aptlyst_billing"))
                exp_w = int(_pg_clock_epoch(wconn)) + 30
                tok = _admin_token(ad_kid, ad_sec, "expiry", org_id, acct_id, bp_id, pool, None, "cc-exp", exp_w, None, None, actor_id)
                barrier3.wait(timeout=5)
                wconn.execute(
                    text("SELECT id FROM billing_ledger.expire_credit_account(:o, :ac, :b, :p, 'cc-exp', :a, :t)"),
                    {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "a": actor_id, "t": tok},
                )
            return "expired"
        except DBAPIError:
            return "failed"

    def _late_reserve_worker() -> str:
        try:
            with pg16_engine.begin() as wconn:
                wconn.execute(text("SET LOCAL ROLE aptlyst_app"))
                exp_w = int(_pg_clock_epoch(wconn)) + 30
                tok = _runtime_token(rt_kid, rt_sec, "reserve", org_id, acct_id, bp_id, pool, 15, "cc-late-res", exp_w, None, "groq", "m1", "v1")
                barrier3.wait(timeout=5)
                wconn.execute(
                    text("SELECT id FROM billing_ledger.reserve_credits(:o, :ac, :b, :p, 15, 'cc-late-res', NULL, 'groq', 'm1', 'v1', :t)"),
                    {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "t": tok},
                )
            return "reserved"
        except DBAPIError:
            return "rejected"

    with ThreadPoolExecutor(max_workers=2) as pool_exec:
        fe = pool_exec.submit(_expire_worker)
        fr = pool_exec.submit(_late_reserve_worker)
        exp_out, res_out = fe.result(), fr.result()
    assert exp_out == "expired"
    assert res_out in ("reserved", "rejected")

    with pg16_engine.connect() as conn:
        acct = conn.execute(
            text("SELECT status, granted_credits, consumed_credits, reserved_credits, expired_credits FROM public.credit_accounts WHERE id = :id"),
            {"id": acct_id},
        ).one()
        assert acct.status == "closing"
        assert acct.granted_credits - acct.consumed_credits - acct.reserved_credits - acct.expired_credits == 0

    # 6d. Real PostgreSQL 40001 (SERIALIZABLE) conflict detection on two sessions
    with pg16_engine.begin() as conn:
        c1_id, c2_id = uuid.uuid4(), uuid.uuid4()
        b1_id, b2_id = uuid.uuid4(), uuid.uuid4()
        _seed_org_period(conn, c1_id, b1_id)
        _seed_org_period(conn, c2_id, b2_id)
    bar_s = threading.Barrier(2)
    def _ser_worker(org_read: uuid.UUID, org_write: uuid.UUID) -> str | None:
        try:
            with pg16_engine.connect().execution_options(isolation_level="SERIALIZABLE") as wconn:
                tx = wconn.begin()
                wconn.execute(text("SELECT name FROM public.organizations WHERE id = :id"), {"id": org_read}).scalar_one()
                bar_s.wait(timeout=5)
                wconn.execute(text("UPDATE public.organizations SET name = 'Updated' WHERE id = :id"), {"id": org_write})
                tx.commit()
            return "ok"
        except DBAPIError as exc:
            return _sqlstate(exc)

    with ThreadPoolExecutor(max_workers=2) as pool_exec:
        f1 = pool_exec.submit(_ser_worker, c1_id, c2_id)
        f2 = pool_exec.submit(_ser_worker, c2_id, c1_id)
        codes = {f1.result(), f2.result()}
    assert "40001" in codes, f"Expected real PG16 40001 serialization conflict, got {codes}"

    # 6e. Real PostgreSQL 40P01 deadlock detection (opposite lock order)
    bar_d = threading.Barrier(2)
    def _deadlock_worker(first_id: uuid.UUID, second_id: uuid.UUID) -> str | None:
        try:
            with pg16_engine.begin() as wconn:
                wconn.execute(text("SELECT id FROM public.organizations WHERE id = :id FOR UPDATE"), {"id": first_id})
                bar_d.wait(timeout=5)
                time.sleep(0.05)
                wconn.execute(text("SELECT id FROM public.organizations WHERE id = :id FOR UPDATE"), {"id": second_id})
            return "ok"
        except DBAPIError as exc:
            return _sqlstate(exc)

    with ThreadPoolExecutor(max_workers=2) as pool_exec:
        d1 = pool_exec.submit(_deadlock_worker, c1_id, c2_id)
        d2 = pool_exec.submit(_deadlock_worker, c2_id, c1_id)
        dcodes = {d1.result(), d2.result()}
    assert "40P01" in dcodes, f"Expected real PG16 40P01 deadlock detection, got {dcodes}"


# ---------------------------------------------------------------------------
# 7. Direct-write privilege denial (INSERT / UPDATE / DELETE) across all
#    5 roles and all 4 protected tables + aptlyst_migrator scope audit
# ---------------------------------------------------------------------------
def test_07_direct_write_privilege_denial_and_migrator_scope(pg16_engine, migrated_keys) -> None:
    org_id, bp_id, actor_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    pool = "managed_trial"
    rt_kid, _, rt_sec = migrated_keys["rt_active"]
    ad_kid, _, ad_sec = migrated_keys["ad_active"]
    protected_roles = ("aptlyst_app", "aptlyst_billing", "anon", "authenticated", "service_role")
    protected_tables = (
        "public.credit_accounts",
        "public.credit_ledger_entries",
        "public.credit_account_lifecycle_events",
        "billing_ledger.hmac_keys",
    )

    with pg16_engine.begin() as conn:
        _seed_org_period(conn, org_id, bp_id)
        exp = int(_pg_clock_epoch(conn)) + 45

        # Seed real rows via approved RPCs so UPDATE/DELETE target existing rows
        conn.execute(text("SET LOCAL ROLE aptlyst_billing"))
        acct_id = conn.execute(
            text("SELECT id FROM billing_ledger.provision_credit_account(:o, :b, :p, 'dw-prov', :a, :t)"),
            {"o": org_id, "b": bp_id, "p": pool, "a": actor_id,
             "t": _admin_token(ad_kid, ad_sec, "provision", org_id, None, bp_id, pool, None, "dw-prov", exp, None, None, actor_id)},
        ).scalar_one()
        ledger_id = conn.execute(
            text("SELECT id FROM billing_ledger.grant_trial_credits(:o, :ac, :b, :p, 100, 'dw-gt', 'seed', :a, :t)"),
            {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "a": actor_id,
             "t": _admin_token(ad_kid, ad_sec, "trial_grant", org_id, acct_id, bp_id, pool, 100, "dw-gt", exp, None, "seed", actor_id)},
        ).scalar_one()
        conn.execute(text("RESET ROLE"))
        lifecycle_id = conn.execute(
            text("SELECT id FROM public.credit_account_lifecycle_events WHERE credit_account_id = :a LIMIT 1"),
            {"a": acct_id},
        ).scalar_one()

        # Catalog check: zero table or column privileges for all 5 roles on all 4 tables
        for role in protected_roles:
            for tbl in protected_tables:
                for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                    assert conn.execute(
                        text("SELECT pg_catalog.has_table_privilege(:r, :t, :p)"),
                        {"r": role, "t": tbl, "p": priv},
                    ).scalar_one() is False, f"{role} has {priv} on {tbl}"
                for cpriv in ("SELECT", "INSERT", "UPDATE"):
                    assert conn.execute(
                        text("SELECT pg_catalog.has_any_column_privilege(:r, :t, :p)"),
                        {"r": role, "t": tbl, "p": cpriv},
                    ).scalar_one() is False, f"{role} has column {cpriv} on {tbl}"

        # Runtime SET LOCAL ROLE direct INSERT / UPDATE / DELETE must all fail with 42501
        fake_id = uuid.uuid4()
        write_stmts = {
            "public.credit_accounts": {
                "INSERT": (
                    "INSERT INTO public.credit_accounts (id, organization_id, billing_period_id, pool_type) "
                    "VALUES (:fid, :o, :b, 'managed_trial')",
                    {"fid": fake_id, "o": org_id, "b": bp_id},
                ),
                "UPDATE": (
                    "UPDATE public.credit_accounts SET granted_credits = 999999 WHERE id = :id",
                    {"id": acct_id},
                ),
                "DELETE": (
                    "DELETE FROM public.credit_accounts WHERE id = :id",
                    {"id": acct_id},
                ),
            },
            "public.credit_ledger_entries": {
                "INSERT": (
                    "INSERT INTO public.credit_ledger_entries "
                    "(id, credit_account_id, organization_id, billing_period_id, pool_type, entry_type, amount_credits, idempotency_key) "
                    "VALUES (:fid, :ac, :o, :b, 'managed_trial', 'trial_grant', 1, 'dw-bad')",
                    {"fid": fake_id, "ac": acct_id, "o": org_id, "b": bp_id},
                ),
                "UPDATE": (
                    "UPDATE public.credit_ledger_entries SET amount_credits = 999999 WHERE id = :id",
                    {"id": ledger_id},
                ),
                "DELETE": (
                    "DELETE FROM public.credit_ledger_entries WHERE id = :id",
                    {"id": ledger_id},
                ),
            },
            "public.credit_account_lifecycle_events": {
                "INSERT": (
                    "INSERT INTO public.credit_account_lifecycle_events "
                    "(id, organization_id, credit_account_id, billing_period_id, pool_type, event_type, new_status, idempotency_key, context_fingerprint, auth_key_id, actor_role) "
                    "VALUES (:fid, :o, :ac, :b, 'managed_trial', 'provisioned', 'active', 'dw-bad-ev', '0', 'k', 'r')",
                    {"fid": fake_id, "o": org_id, "ac": acct_id, "b": bp_id},
                ),
                "UPDATE": (
                    "UPDATE public.credit_account_lifecycle_events SET new_status = 'closed' WHERE id = :id",
                    {"id": lifecycle_id},
                ),
                "DELETE": (
                    "DELETE FROM public.credit_account_lifecycle_events WHERE id = :id",
                    {"id": lifecycle_id},
                ),
            },
            "billing_ledger.hmac_keys": {
                "INSERT": (
                    "INSERT INTO billing_ledger.hmac_keys "
                    "(key_id, audience, secret_bytes, status, not_before) "
                    "VALUES ('dw_bad_key', 'aptlyst-billing-runtime', pg_catalog.decode('0000000000000000000000000000000000000000000000000000000000000000', 'hex'), 'active', pg_catalog.now())",
                    {},
                ),
                "UPDATE": (
                    "UPDATE billing_ledger.hmac_keys SET status = 'revoked', revoked_at = pg_catalog.now() WHERE key_id = :k",
                    {"k": rt_kid},
                ),
                "DELETE": (
                    "DELETE FROM billing_ledger.hmac_keys WHERE key_id = :k",
                    {"k": rt_kid},
                ),
            },
        }

        for role in protected_roles:
            for tbl in protected_tables:
                for op_name, (sql_stmt, params) in write_stmts[tbl].items():
                    sp = conn.begin_nested()
                    try:
                        conn.execute(text(f"SET LOCAL ROLE {role}"))
                        with pytest.raises(DBAPIError) as exc:
                            conn.execute(text(sql_stmt), params)
                        assert _sqlstate(exc.value) == "42501", (
                            f"{role} {op_name} on {tbl} raised {_sqlstate(exc.value)} instead of 42501"
                        )
                    finally:
                        sp.rollback()

        # Verify aptlyst_migrator least-privilege attributes, memberships, and scoped grants
        role_rows = conn.execute(
            text(
                "SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolinherit, rolbypassrls "
                "FROM pg_catalog.pg_roles "
                "WHERE rolname IN ('aptlyst_migrator', 'aptlyst_app', 'aptlyst_billing')"
            )
        ).all()
        assert len(role_rows) == 3
        for r in role_rows:
            assert (r.rolsuper, r.rolcreatedb, r.rolcreaterole, r.rolinherit, r.rolbypassrls) == (
                False, False, False, False, False
            ), f"Unexpected attributes for {r.rolname}: {r}"

        # No unintended memberships between our 3 custom roles
        memberships = conn.execute(
            text(
                "SELECT r.rolname AS role, m.rolname AS member "
                "FROM pg_catalog.pg_auth_members am "
                "JOIN pg_catalog.pg_roles r ON r.oid = am.roleid "
                "JOIN pg_catalog.pg_roles m ON m.oid = am.member "
                "WHERE m.rolname IN ('aptlyst_migrator', 'aptlyst_app', 'aptlyst_billing') "
                "   OR r.rolname IN ('aptlyst_migrator', 'aptlyst_app', 'aptlyst_billing')"
            )
        ).all()
        assert memberships == [], f"Unexpected role memberships: {memberships}"

        # Scoped column privileges on public.organization_billing_periods for aptlyst_migrator
        assert conn.execute(text("SELECT pg_catalog.has_column_privilege('aptlyst_migrator', 'public.organization_billing_periods', 'id', 'SELECT')")).scalar_one() is True
        assert conn.execute(text("SELECT pg_catalog.has_column_privilege('aptlyst_migrator', 'public.organization_billing_periods', 'organization_id', 'SELECT')")).scalar_one() is True
        assert conn.execute(text("SELECT pg_catalog.has_column_privilege('aptlyst_migrator', 'public.organization_billing_periods', 'id', 'UPDATE')")).scalar_one() is True
        assert conn.execute(text("SELECT pg_catalog.has_column_privilege('aptlyst_migrator', 'public.organization_billing_periods', 'monthly_token_quota', 'UPDATE')")).scalar_one() is False
        assert conn.execute(text("SELECT pg_catalog.has_column_privilege('aptlyst_migrator', 'public.organization_billing_periods', 'plan_tier', 'UPDATE')")).scalar_one() is False
        assert conn.execute(text("SELECT pg_catalog.has_table_privilege('aptlyst_migrator', 'public.organization_billing_periods', 'INSERT')")).scalar_one() is False
        assert conn.execute(text("SELECT pg_catalog.has_table_privilege('aptlyst_migrator', 'public.organization_billing_periods', 'DELETE')")).scalar_one() is False

        # Runtime proof: aptlyst_migrator cannot update business column monthly_token_quota
        sp = conn.begin_nested()
        try:
            conn.execute(text("SET LOCAL ROLE aptlyst_migrator"))
            with pytest.raises(DBAPIError) as exc:
                conn.execute(
                    text("UPDATE public.organization_billing_periods SET monthly_token_quota = 999 WHERE id = :id"),
                    {"id": bp_id},
                )
            assert _sqlstate(exc.value) == "42501"
        finally:
            sp.rollback()

        # Verify pgcrypto schema USAGE is granted to aptlyst_migrator and NOT to runtime/billing roles
        ext_schema = conn.execute(
            text(
                "SELECT n.nspname FROM pg_catalog.pg_extension e "
                "JOIN pg_catalog.pg_namespace n ON n.oid = e.extnamespace "
                "WHERE e.extname = 'pgcrypto'"
            )
        ).scalar_one()
        assert conn.execute(
            text("SELECT pg_catalog.has_schema_privilege('aptlyst_migrator', :s, 'USAGE')"),
            {"s": ext_schema},
        ).scalar_one() is True
        for role in ("aptlyst_app", "aptlyst_billing"):
            assert conn.execute(
                text("SELECT pg_catalog.has_schema_privilege(:r, :s, 'USAGE')"),
                {"r": role, "s": ext_schema},
            ).scalar_one() is False

        # Verify approved RPC still works and seeded counters were untouched by denied writes
        conn.execute(text("SET LOCAL ROLE aptlyst_app"))
        res_tok = _runtime_token(rt_kid, rt_sec, "reserve", org_id, acct_id, bp_id, pool, 10, "dw-ok-res", exp, None, "groq", "m1", "v1")
        conn.execute(
            text("SELECT id FROM billing_ledger.reserve_credits(:o, :ac, :b, :p, 10, 'dw-ok-res', NULL, 'groq', 'm1', 'v1', :t)"),
            {"o": org_id, "ac": acct_id, "b": bp_id, "p": pool, "t": res_tok},
        )
        conn.execute(text("RESET ROLE"))
        acct_after = conn.execute(
            text("SELECT granted_credits, reserved_credits, consumed_credits, expired_credits FROM public.credit_accounts WHERE id = :id"),
            {"id": acct_id},
        ).one()
        assert (acct_after.granted_credits, acct_after.reserved_credits, acct_after.consumed_credits, acct_after.expired_credits) == (100, 10, 0, 0)

