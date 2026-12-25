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


@pytest.mark.asyncio
async def test_f31_rls_and_privilege_matrix() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL)  # type: ignore[arg-type]
    tables = (
        "chatbot_provider_configs",
        "session_allowances",
        "prepaid_session_packs",
        "conversation_sessions",
    )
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

            for role in ("anon", "authenticated", "service_role", "aptlyst_app", "aptlyst_billing"):
                role_exists = (
                    await conn.execute(
                        text("SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = :r"),
                        {"r": role},
                    )
                ).scalar()
                if not role_exists:
                    continue
                for tbl in tables:
                    for stmt in (
                        f"SELECT 1 FROM public.{tbl} LIMIT 1",
                        f"DELETE FROM public.{tbl} WHERE false",
                    ):
                        await conn.begin()
                        await conn.execute(text(f"SET LOCAL ROLE {role}"))
                        with pytest.raises(DBAPIError) as exc:
                            await conn.execute(text(stmt))
                        assert "42501" in str(exc.value)
                        await conn.rollback()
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
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    period_a = uuid.uuid4()
    try:
        async with engine.begin() as conn:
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
                text("INSERT INTO organizations (id, name, slug) VALUES (:id, 'Org A', :slug)"),
                {"id": org_a, "slug": f"f31-a-{org_a.hex[:8]}"},
            )
            await conn.execute(
                text("INSERT INTO organizations (id, name, slug) VALUES (:id, 'Org B', :slug)"),
                {"id": org_b, "slug": f"f31-b-{org_b.hex[:8]}"},
            )
            await conn.execute(
                text(
                    "INSERT INTO organization_billing_periods "
                    "(id, organization_id, plan_tier, period_start, period_end, is_active, is_blocked) "
                    "VALUES (:id, :org, 'starter', :ps, :pe, true, false)"
                ),
                {"id": period_a, "org": org_a, "ps": now, "pe": now + timedelta(days=30)},
            )
            acct_inc = uuid.uuid4()
            acct_pur = uuid.uuid4()
            for aid, pool in ((acct_inc, "included"), (acct_pur, "purchased")):
                await conn.execute(
                    text(
                        "INSERT INTO public.credit_accounts "
                        "(id, organization_id, billing_period_id, pool_type, status, granted_credits) "
                        "VALUES (:id, :org, :bp, :pool, 'active', 1000000000)"
                    ),
                    {"id": aid, "org": org_a, "bp": period_a, "pool": pool},
                )

            # Valid discovery for both pools (micro-credit scale preserved)
            tok = _sign_discovery_token(
                key_id=key_id, secret=secret, org_id=org_a, period_id=period_a, pool_type=None, limit=10, offset=0
            )
            await conn.execute(text("SET LOCAL ROLE aptlyst_app"))
            rows = (
                await conn.execute(
                    text("SELECT * FROM billing_ledger.list_credit_accounts(:o, :p, NULL, 10, 0, :t)"),
                    {"o": org_a, "p": period_a, "t": tok},
                )
            ).mappings().all()
            assert {r["pool_type"] for r in rows} == {"included", "purchased"}
            assert all(r["granted_credits"] == 1_000_000_000 for r in rows)

            # Optional pool filter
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

            # Cross-tenant org mismatch fails
            with pytest.raises(DBAPIError):
                await conn.execute(
                    text("SELECT * FROM billing_ledger.list_credit_accounts(:o, :p, NULL, 10, 0, :t)"),
                    {"o": org_b, "p": period_a, "t": tok},
                )
            await conn.rollback()
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM billing_ledger.hmac_keys WHERE key_id = :kid"),
                {"kid": key_id},
            )
        await engine.dispose()
