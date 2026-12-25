"""Isolated PostgreSQL 16 integration tests for Stage F.3 / F.3.1 schema & RPC security.

Requires `POSTGRES_TEST_URL` pointing to a disposable PostgreSQL 16 database
migrated to Alembic head `a0b1c2d3e4f9`. Skips cleanly when unset so offline
runs never touch shared or production databases.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping isolated PostgreSQL 16 tests.",
)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _sign_discovery_token(
    *,
    key_id: str,
    secret: bytes,
    org_id: uuid.UUID,
    period_id: uuid.UUID,
    pool_type: str | None,
    limit: int,
    offset: int,
    audience: str = "aptlyst-billing-read",
    operation: str = "list_accounts",
    credit_account_id: uuid.UUID | None = None,
    exp_offset_s: int = 30,
) -> str:
    """Build the canonical v1.<key_id>.<b64url(11-claim-pipe-payload)>.<b64url(hmac)> token."""
    exp = int(time.time()) + exp_offset_s
    acct_seg = "-" if credit_account_id is None else str(credit_account_id).lower()
    pool_seg = "-" if pool_type is None else _b64url(pool_type.encode("utf-8"))
    payload = "|".join(
        [
            "v1",
            key_id,
            audience,
            operation,
            str(org_id).lower(),
            acct_seg,
            str(period_id).lower(),
            pool_seg,
            str(limit),
            str(offset),
            str(exp),
        ]
    )
    payload_bytes = payload.encode("utf-8")
    sig = hmac.new(secret, payload_bytes, hashlib.sha256).digest()
    return f"v1.{key_id}.{_b64url(payload_bytes)}.{_b64url(sig)}"


def _is_insufficient_privilege(exc: DBAPIError) -> bool:
    orig = getattr(exc, "orig", exc)
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return sqlstate == "42501" or "permission denied" in str(exc).lower()


@pytest.mark.asyncio
async def test_f31_rls_and_privilege_matrix() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL)  # type: ignore[arg-type]
    tables = (
        "chatbot_provider_configs",
        "session_allowances",
        "prepaid_session_packs",
        "conversation_sessions",
    )
    expected_roles = ("anon", "authenticated", "service_role", "aptlyst_app", "aptlyst_billing")
    try:
        async with engine.connect() as conn:
            for tbl in tables:
                rls = (
                    await conn.execute(
                        text(
                            "SELECT relrowsecurity FROM pg_class c "
                            "JOIN pg_namespace n ON n.oid = c.relnamespace "
                            "WHERE n.nspname = 'public' AND c.relname = :t"
                        ),
                        {"t": tbl},
                    )
                ).scalar_one()
                assert rls is True, f"RLS must be enabled on {tbl}"

            for role in expected_roles:
                role_exists = (
                    await conn.execute(
                        text("SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = :r"),
                        {"r": role},
                    )
                ).scalar()
                assert role_exists == 1, f"Expected role {role} must exist in CI PG16"
            await conn.rollback()

            # Test SELECT, UPDATE, DELETE, and INSERT denial across all 5 roles x 4 tables
            for role in expected_roles:
                for tbl in tables:
                    for stmt in (
                        f"SELECT 1 FROM public.{tbl} LIMIT 1",
                        f"UPDATE public.{tbl} SET id = id WHERE false",
                        f"DELETE FROM public.{tbl} WHERE false",
                        f"INSERT INTO public.{tbl} DEFAULT VALUES",
                    ):
                        async with conn.begin():
                            await conn.execute(text(f"SET LOCAL ROLE {role}"))
                            with pytest.raises(DBAPIError) as exc:
                                await conn.execute(text(stmt))
                            assert _is_insufficient_privilege(exc.value), (
                                f"Expected 42501 for role={role} stmt={stmt!r}, got {exc.value}"
                            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_f31_security_definer_and_session_window_check() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL)  # type: ignore[arg-type]
    try:
        async with engine.connect() as conn:
            for fn_name in (
                "validate_chatbot_provider_config_key",
                "_verify_account_discovery_token",
                "list_credit_accounts",
            ):
                row = (
                    await conn.execute(
                        text(
                            "SELECT p.prosecdef, pg_get_userbyid(p.proowner) AS owner, p.proconfig "
                            "FROM pg_proc p "
                            "JOIN pg_namespace n ON n.oid = p.pronamespace "
                            "WHERE n.nspname = 'billing_ledger' AND p.proname = :f"
                        ),
                        {"f": fn_name},
                    )
                ).mappings().one()
                assert row["prosecdef"] is True
                assert row["owner"] == "aptlyst_migrator"
                assert row["proconfig"] is not None and any("search_path=" in c for c in row["proconfig"])

            # Verify exact 30-minute window CHECK exists
            ck = (
                await conn.execute(
                    text(
                        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conname = 'ck_conv_sessions_window'"
                    )
                )
            ).scalar_one()
            assert "30" in ck
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_f31_account_discovery_hmac_security_and_isolation() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL)  # type: ignore[arg-type]
    key_id = f"f31_rd_{uuid.uuid4().hex[:8]}"
    secret = os.urandom(32)
    wrong_secret = os.urandom(32)
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    period_a = uuid.uuid4()
    try:
        async with engine.connect() as conn:
            trans = await conn.begin()
            try:
                await conn.execute(
                    text(
                        "INSERT INTO billing_ledger.hmac_keys "
                        "(key_id, audience, secret_bytes, status, not_before) "
                        "VALUES (:kid, 'aptlyst-billing-read', :sec, 'active', now() - interval '1 minute')"
                    ),
                    {"kid": key_id, "sec": secret},
                )
                now = datetime.now(timezone.utc)
                await conn.execute(
                    text("INSERT INTO organizations (id, name) VALUES (:id, 'Org A')"),
                    {"id": org_a},
                )
                await conn.execute(
                    text("INSERT INTO organizations (id, name) VALUES (:id, 'Org B')"),
                    {"id": org_b},
                )
                await conn.execute(
                    text(
                        "INSERT INTO organization_billing_periods "
                        "(id, organization_id, plan_tier, monthly_token_quota, period_start, period_end, is_active, is_blocked) "
                        "VALUES (:id, :org, 'starter', 1000000, :ps, :pe, true, false)"
                    ),
                    {"id": period_a, "org": org_a, "ps": now, "pe": now + timedelta(days=30)},
                )
                for pool in ("included", "purchased"):
                    await conn.execute(
                        text(
                            "INSERT INTO public.credit_accounts "
                            "(id, organization_id, billing_period_id, pool_type, status, granted_credits) "
                            "VALUES (:id, :org, :bp, :pool, 'active', 1000000000)"
                        ),
                        {"id": uuid.uuid4(), "org": org_a, "bp": period_a, "pool": pool},
                    )

                # Switch to runtime role inside the transaction
                await conn.execute(text("SET LOCAL ROLE aptlyst_app"))

                # 1. Valid discovery for both pools (micro-credit scale preserved)
                tok = _sign_discovery_token(
                    key_id=key_id, secret=secret, org_id=org_a, period_id=period_a, pool_type=None, limit=10, offset=0
                )
                rows = (
                    await conn.execute(
                        text("SELECT * FROM billing_ledger.list_credit_accounts(:o, :p, NULL, 10, 0, :t)"),
                        {"o": org_a, "p": period_a, "t": tok},
                    )
                ).mappings().all()
                assert {r["pool_type"] for r in rows} == {"included", "purchased"}
                assert all(r["granted_credits"] == 1_000_000_000 for r in rows)

                # 2. Optional pool filter
                tok_inc = _sign_discovery_token(
                    key_id=key_id, secret=secret, org_id=org_a, period_id=period_a, pool_type="included", limit=10, offset=0
                )
                rows_inc = (
                    await conn.execute(
                        text("SELECT * FROM billing_ledger.list_credit_accounts(:o, :p, 'included', 10, 0, :t)"),
                        {"o": org_a, "p": period_a, "t": tok_inc},
                    )
                ).mappings().all()
                assert len(rows_inc) == 1 and rows_inc[0]["pool_type"] == "included"

                # 3. Cross-tenant org mismatch fails
                with pytest.raises(DBAPIError):
                    async with conn.begin_nested():
                        await conn.execute(
                            text("SELECT * FROM billing_ledger.list_credit_accounts(:o, :p, NULL, 10, 0, :t)"),
                            {"o": org_b, "p": period_a, "t": tok},
                        )

                # 4. Invalid signature fails
                bad_sig = _sign_discovery_token(
                    key_id=key_id, secret=wrong_secret, org_id=org_a, period_id=period_a, pool_type=None, limit=10, offset=0
                )
                with pytest.raises(DBAPIError):
                    async with conn.begin_nested():
                        await conn.execute(
                            text("SELECT * FROM billing_ledger.list_credit_accounts(:o, :p, NULL, 10, 0, :t)"),
                            {"o": org_a, "p": period_a, "t": bad_sig},
                        )

                # 5. Expired token fails
                expired_tok = _sign_discovery_token(
                    key_id=key_id, secret=secret, org_id=org_a, period_id=period_a, pool_type=None, limit=10, offset=0, exp_offset_s=-20
                )
                with pytest.raises(DBAPIError):
                    async with conn.begin_nested():
                        await conn.execute(
                            text("SELECT * FROM billing_ledger.list_credit_accounts(:o, :p, NULL, 10, 0, :t)"),
                            {"o": org_a, "p": period_a, "t": expired_tok},
                        )

                # 6. Wrong audience fails
                wrong_aud = _sign_discovery_token(
                    key_id=key_id, secret=secret, org_id=org_a, period_id=period_a, pool_type=None, limit=10, offset=0, audience="aptlyst-billing-runtime"
                )
                with pytest.raises(DBAPIError):
                    async with conn.begin_nested():
                        await conn.execute(
                            text("SELECT * FROM billing_ledger.list_credit_accounts(:o, :p, NULL, 10, 0, :t)"),
                            {"o": org_a, "p": period_a, "t": wrong_aud},
                        )

                # 7. Wrong operation fails
                wrong_op = _sign_discovery_token(
                    key_id=key_id, secret=secret, org_id=org_a, period_id=period_a, pool_type=None, limit=10, offset=0, operation="list_ledger"
                )
                with pytest.raises(DBAPIError):
                    async with conn.begin_nested():
                        await conn.execute(
                            text("SELECT * FROM billing_ledger.list_credit_accounts(:o, :p, NULL, 10, 0, :t)"),
                            {"o": org_a, "p": period_a, "t": wrong_op},
                        )

                # 8. Out-of-bounds pagination fails
                for lim, off in ((0, 0), (101, 0), (10, -1)):
                    bad_pg = _sign_discovery_token(
                        key_id=key_id, secret=secret, org_id=org_a, period_id=period_a, pool_type=None, limit=lim, offset=off
                    )
                    with pytest.raises(DBAPIError):
                        async with conn.begin_nested():
                            await conn.execute(
                                text("SELECT * FROM billing_ledger.list_credit_accounts(:o, :p, NULL, :l, :of, :t)"),
                                {"o": org_a, "p": period_a, "l": lim, "of": off, "t": bad_pg},
                            )
            finally:
                await trans.rollback()
    finally:
        await engine.dispose()
