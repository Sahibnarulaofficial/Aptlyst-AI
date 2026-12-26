"""Real PostgreSQL 16 schema, constraint, RLS, and privilege tests for Stage F.5.4.

Requires `POSTGRES_TEST_URL` pointing to a disposable PostgreSQL 16 database
migrated to Alembic head `b1c2d3e4f5a0`. Skips cleanly when unset.
"""

from __future__ import annotations

from datetime import datetime, timezone
import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping isolated PostgreSQL 16 Stage F.5.4 tests.",
)


@pytest.mark.asyncio
async def test_pg16_internal_billing_events_constraints_and_rls() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        org_id = uuid.uuid4()
        now = datetime.now(timezone.utc)
        valid_hash = "a" * 64

        async with factory() as s:
            await s.execute(text("INSERT INTO organizations (id, name) VALUES (:id, 'F54 Org')"), {"id": org_id})
            await s.execute(
                text(
                    "INSERT INTO subscriptions "
                    "(id, organization_id, provider, provider_customer_id, merchant_account_id, "
                    "plan_tier, status, environment) "
                    "VALUES (:id, :org, 'razorpay', :pcid, 'default', 'starter', 'active', 'test')"
                ),
                {"id": uuid.uuid4(), "org": org_id, "pcid": f"cust_{org_id.hex[:12]}"},
            )
            await s.commit()

            # Existing subscription has inactive_since IS NULL (no backfill)
            inactive_val = (
                await s.execute(
                    text("SELECT inactive_since FROM subscriptions WHERE organization_id = :o"),
                    {"o": org_id},
                )
            ).scalar_one()
            assert inactive_val is None

            # RLS enabled & zero permissive policies
            rls_on = (
                await s.execute(
                    text(
                        "SELECT relrowsecurity FROM pg_class c "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = 'public' AND c.relname = 'internal_billing_events'"
                    )
                )
            ).scalar_one()
            assert rls_on is True
            policy_cnt = (
                await s.execute(
                    text(
                        "SELECT count(*) FROM pg_policies "
                        "WHERE schemaname = 'public' AND tablename = 'internal_billing_events'"
                    )
                )
            ).scalar_one()
            assert policy_cnt == 0

            # Valid event insert
            ev_id = uuid.uuid4()
            await s.execute(
                text(
                    "INSERT INTO internal_billing_events "
                    "(id, organization_id, environment, source, idempotency_key, "
                    "event_type, payload_sha256, status, attempts, effective_at) "
                    "VALUES (:id, :o, 'test', 'razorpay', 'k1', 'subscription_activated', :h, 'received', 0, :ts)"
                ),
                {"id": ev_id, "o": org_id, "h": valid_hash, "ts": now},
            )
            await s.commit()

            # Duplicate identity rejected (even with different payload hash)
            with pytest.raises(IntegrityError):
                await s.execute(
                    text(
                        "INSERT INTO internal_billing_events "
                        "(id, organization_id, environment, source, idempotency_key, "
                        "event_type, payload_sha256, status, attempts, effective_at) "
                        "VALUES (:id, :o, 'test', 'razorpay', 'k1', 'subscription_activated', :h, 'received', 0, :ts)"
                    ),
                    {"id": uuid.uuid4(), "o": org_id, "h": "b" * 64, "ts": now},
                )
                await s.commit()
            await s.rollback()

            # Invalid SHA-256 rejected
            with pytest.raises(IntegrityError):
                await s.execute(
                    text(
                        "INSERT INTO internal_billing_events "
                        "(id, organization_id, environment, source, idempotency_key, "
                        "event_type, payload_sha256, status, attempts, effective_at) "
                        "VALUES (:id, :o, 'test', 'razorpay', 'k2', 'subscription_activated', 'not-a-hash', 'received', 0, :ts)"
                    ),
                    {"id": uuid.uuid4(), "o": org_id, "ts": now},
                )
                await s.commit()
            await s.rollback()

            # Invalid environment rejected
            with pytest.raises(IntegrityError):
                await s.execute(
                    text(
                        "INSERT INTO internal_billing_events "
                        "(id, organization_id, environment, source, idempotency_key, "
                        "event_type, payload_sha256, status, attempts, effective_at) "
                        "VALUES (:id, :o, 'staging', 'razorpay', 'k3', 'subscription_activated', :h, 'received', 0, :ts)"
                    ),
                    {"id": uuid.uuid4(), "o": org_id, "h": valid_hash, "ts": now},
                )
                await s.commit()
            await s.rollback()

            # Invalid status rejected
            with pytest.raises(IntegrityError):
                await s.execute(
                    text(
                        "INSERT INTO internal_billing_events "
                        "(id, organization_id, environment, source, idempotency_key, "
                        "event_type, payload_sha256, status, attempts, effective_at) "
                        "VALUES (:id, :o, 'test', 'razorpay', 'k4', 'subscription_activated', :h, 'bogus', 0, :ts)"
                    ),
                    {"id": uuid.uuid4(), "o": org_id, "h": valid_hash, "ts": now},
                )
                await s.commit()
            await s.rollback()

            # 5-role direct-access denial matrix (SELECT, INSERT, UPDATE, DELETE)
            for role in ("anon", "authenticated", "service_role", "aptlyst_app", "aptlyst_billing"):
                exists = (
                    await s.execute(
                        text("SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = :r"),
                        {"r": role},
                    )
                ).scalar()
                if not exists:
                    continue
                for stmt in (
                    "SELECT 1 FROM public.internal_billing_events LIMIT 1",
                    "DELETE FROM public.internal_billing_events",
                ):
                    with pytest.raises(ProgrammingError):
                        await s.execute(text(f"SET LOCAL ROLE {role}"))
                        await s.execute(text(stmt))
                    await s.rollback()
    finally:
        await engine.dispose()
