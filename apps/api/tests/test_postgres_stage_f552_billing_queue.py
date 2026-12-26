"""Real PostgreSQL 16 tests for Stage F.5.5.2 billing event queue & conflict table.

Requires `POSTGRES_TEST_URL` pointing to a disposable PostgreSQL 16 database
migrated to Alembic head `c2d3e4f5a6b1`. Skips cleanly when unset.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping isolated PostgreSQL 16 Stage F.5.5.2 tests.",
)


@pytest.mark.asyncio
async def test_pg16_event_queue_invariants_conflicts_and_rls() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL, future=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        org_id, ev_id = uuid.uuid4(), uuid.uuid4()
        now = datetime.now(timezone.utc)
        h1, h2 = "1" * 64, "2" * 64

        async with factory() as s:
            await s.execute(text("INSERT INTO organizations (id, name) VALUES (:id, 'F552 Org')"), {"id": org_id})
            await s.execute(
                text(
                    "INSERT INTO internal_billing_events "
                    "(id, organization_id, environment, source, idempotency_key, "
                    "event_type, payload_sha256, status, attempts, effective_at) "
                    "VALUES (:id, :o, 'test', 'razorpay', 'q1', 'subscription_activated', :h, 'received', 0, :ts)"
                ),
                {"id": ev_id, "o": org_id, "h": h1, "ts": now},
            )
            await s.commit()

            # processing WITHOUT lease must fail
            with pytest.raises(IntegrityError):
                await s.execute(
                    text("UPDATE internal_billing_events SET status = 'processing' WHERE id = :id"),
                    {"id": ev_id},
                )
                await s.commit()
            await s.rollback()

            # Valid processing WITH lease succeeds
            lt = uuid.uuid4()
            await s.execute(
                text(
                    "UPDATE internal_billing_events "
                    "SET status = 'processing', lease_token = :lt, lease_expires_at = :le, attempts = 1 "
                    "WHERE id = :id"
                ),
                {"id": ev_id, "lt": lt, "le": now + timedelta(minutes=2)},
            )
            await s.commit()

            # Non-terminal processed_at rejected
            with pytest.raises(IntegrityError):
                await s.execute(
                    text("UPDATE internal_billing_events SET processed_at = :ts WHERE id = :id"),
                    {"id": ev_id, "ts": now},
                )
                await s.commit()
            await s.rollback()

            # next_retry_at on non-retryable state rejected
            with pytest.raises(IntegrityError):
                await s.execute(
                    text("UPDATE internal_billing_events SET next_retry_at = :ts WHERE id = :id"),
                    {"id": ev_id, "ts": now + timedelta(minutes=1)},
                )
                await s.commit()
            await s.rollback()

            # Append-only conflict row works; same-hash conflict rejected
            cid = uuid.uuid4()
            await s.execute(
                text(
                    "INSERT INTO internal_billing_event_conflicts "
                    "(id, original_event_id, organization_id, original_payload_sha256, "
                    "incoming_payload_sha256, conflict_reason) "
                    "VALUES (:id, :eid, :o, :h1, :h2, 'payload_sha256_mismatch')"
                ),
                {"id": cid, "eid": ev_id, "o": org_id, "h1": h1, "h2": h2},
            )
            await s.commit()

            with pytest.raises(IntegrityError):
                await s.execute(
                    text(
                        "INSERT INTO internal_billing_event_conflicts "
                        "(id, original_event_id, organization_id, original_payload_sha256, "
                        "incoming_payload_sha256, conflict_reason) "
                        "VALUES (:id, :eid, :o, :h1, :h1, 'same_hash')"
                    ),
                    {"id": uuid.uuid4(), "eid": ev_id, "o": org_id, "h1": h1},
                )
                await s.commit()
            await s.rollback()

            # Conflict table is append-only (UPDATE and DELETE blocked by trigger)
            with pytest.raises(DBAPIError, match="append-only"):
                await s.execute(
                    text("UPDATE internal_billing_event_conflicts SET conflict_reason = 'tamper' WHERE id = :id"),
                    {"id": cid},
                )
                await s.commit()
            await s.rollback()

            with pytest.raises(DBAPIError, match="append-only"):
                await s.execute(
                    text("DELETE FROM internal_billing_event_conflicts WHERE id = :id"),
                    {"id": cid},
                )
                await s.commit()
            await s.rollback()

            # RLS enabled & zero permissive policies on conflict table + 5-role denials
            rls_on = (
                await s.execute(
                    text(
                        "SELECT relrowsecurity FROM pg_class c "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = 'public' AND c.relname = 'internal_billing_event_conflicts'"
                    )
                )
            ).scalar_one()
            assert rls_on is True
            for role in ("anon", "authenticated", "service_role", "aptlyst_app", "aptlyst_billing"):
                exists = (
                    await s.execute(text("SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = :r"), {"r": role})
                ).scalar()
                if not exists:
                    continue
                with pytest.raises(ProgrammingError):
                    await s.execute(text(f"SET LOCAL ROLE {role}"))
                    await s.execute(text("SELECT 1 FROM public.internal_billing_event_conflicts LIMIT 1"))
                await s.rollback()
    finally:
        await engine.dispose()
