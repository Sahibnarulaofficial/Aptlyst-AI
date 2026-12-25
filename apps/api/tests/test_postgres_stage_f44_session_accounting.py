"""Real PostgreSQL 16 concurrency tests for Stage F.4.4 / F.4.4.2 Session Accounting.

Requires `POSTGRES_TEST_URL` pointing to a disposable PostgreSQL 16 database
migrated to Alembic head `a0b1c2d3e4f9`. Skips cleanly when unset so offline
runs never touch shared or production databases.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.services.billing.session_accounting import (
    SessionAllowanceExhaustedError,
    SessionConcurrencyConflictError,
    expire_stale_session,
    record_visitor_message_session,
)

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL,
    reason="POSTGRES_TEST_URL not set; skipping isolated PostgreSQL 16 concurrency tests.",
)


async def _seed_org_and_bot(
    session: AsyncSession,
    *,
    granted_sessions: int = 0,
    pack_grants: tuple[int, ...] = (),
) -> dict[str, uuid.UUID | list[uuid.UUID]]:
    now = datetime.now(timezone.utc)
    org_id = uuid.uuid4()
    bot_id = uuid.uuid4()
    conv1_id = uuid.uuid4()
    conv2_id = uuid.uuid4()
    bp_id = uuid.uuid4()
    sub_id = uuid.uuid4()
    allow_id = uuid.uuid4()
    pack_ids: list[uuid.UUID] = []

    await session.execute(
        text("INSERT INTO organizations (id, name) VALUES (:id, 'F442 Org')"),
        {"id": org_id},
    )
    await session.execute(
        text("INSERT INTO chatbots (id, organization_id, name, status) VALUES (:id, :org, 'Bot', 'active')"),
        {"id": bot_id, "org": org_id},
    )
    for cid in (conv1_id, conv2_id):
        await session.execute(
            text(
                "INSERT INTO conversations (id, organization_id, chatbot_id, visitor_id, status) "
                "VALUES (:id, :org, :bot, 'v1', 'active')"
            ),
            {"id": cid, "org": org_id, "bot": bot_id},
        )
    await session.execute(
        text(
            "INSERT INTO subscriptions "
            "(id, organization_id, provider, provider_customer_id, merchant_account_id, "
            "plan_tier, status, environment, current_period_start, current_period_end) "
            "VALUES (:id, :org, 'razorpay', :pcid, 'default', 'starter', 'active', 'test', :ps, :pe)"
        ),
        {
            "id": sub_id,
            "org": org_id,
            "pcid": f"cust_{sub_id.hex[:12]}",
            "ps": now - timedelta(days=1),
            "pe": now + timedelta(days=30),
        },
    )
    await session.execute(
        text(
            "INSERT INTO organization_billing_periods "
            "(id, organization_id, subscription_id, plan_tier, monthly_token_quota, period_start, period_end, is_active, is_blocked) "
            "VALUES (:id, :org, :sub, 'starter', 1000000, :ps, :pe, true, false)"
        ),
        {"id": bp_id, "org": org_id, "sub": sub_id, "ps": now - timedelta(days=1), "pe": now + timedelta(days=30)},
    )
    await session.execute(
        text(
            "INSERT INTO session_allowances "
            "(id, organization_id, billing_period_id, granted_sessions, consumed_sessions, status) "
            "VALUES (:id, :org, :bp, :g, 0, 'active')"
        ),
        {"id": allow_id, "org": org_id, "bp": bp_id, "g": granted_sessions},
    )
    for idx, grant in enumerate(pack_grants):
        pid = uuid.uuid4()
        pack_ids.append(pid)
        await session.execute(
            text(
                "INSERT INTO prepaid_session_packs "
                "(id, organization_id, purchase_reference, granted_sessions, consumed_sessions, status, purchased_at) "
                "VALUES (:id, :org, :ref, :g, 0, 'active', :pa)"
            ),
            {
                "id": pid,
                "org": org_id,
                "ref": f"pack-{idx}-{pid.hex[:8]}",
                "g": grant,
                "pa": now - timedelta(days=10 - idx),
            },
        )
    await session.commit()
    return {
        "org_id": org_id,
        "bot_id": bot_id,
        "conv1_id": conv1_id,
        "conv2_id": conv2_id,
        "bp_id": bp_id,
        "allow_id": allow_id,
        "pack_ids": pack_ids,
    }


@pytest.mark.asyncio
async def test_pg16_concurrent_first_messages_same_conversation_no_duplicate_active() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL)  # type: ignore[arg-type]
    maker = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with maker() as setup_db:
            ids = await _seed_org_and_bot(setup_db, granted_sessions=5)

        async def worker(idem: str) -> tuple[str, bool]:
            async with maker() as db:
                res = await record_visitor_message_session(
                    db,
                    conversation_id=ids["conv1_id"],  # type: ignore[arg-type]
                    chatbot_id=ids["bot_id"],  # type: ignore[arg-type]
                    expected_tenant_org_id=ids["org_id"],  # type: ignore[arg-type]
                    idempotency_key=idem,
                )
                await db.commit()
                return res.action, res.session_consumed

        outcomes = await asyncio.gather(
            worker(f"same-conv-1-{uuid.uuid4().hex}"),
            worker(f"same-conv-2-{uuid.uuid4().hex}"),
        )
        actions = [o[0] for o in outcomes]
        assert actions.count("created") == 1
        assert actions.count("refreshed") == 1
        assert sum(1 for o in outcomes if o[1]) == 1

        async with maker() as check_db:
            active_cnt = (
                await check_db.execute(
                    text("SELECT count(*) FROM conversation_sessions WHERE conversation_id = :c AND status = 'active'"),
                    {"c": ids["conv1_id"]},
                )
            ).scalar_one()
            assert active_cnt == 1
            consumed = (
                await check_db.execute(
                    text("SELECT consumed_sessions FROM session_allowances WHERE id = :a"),
                    {"a": ids["allow_id"]},
                )
            ).scalar_one()
            assert consumed == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pg16_concurrent_final_included_allowance_unit() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL)  # type: ignore[arg-type]
    maker = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with maker() as setup_db:
            ids = await _seed_org_and_bot(setup_db, granted_sessions=1)

        async def worker(conv_id: uuid.UUID, idem: str) -> str:
            async with maker() as db:
                try:
                    res = await record_visitor_message_session(
                        db,
                        conversation_id=conv_id,
                        chatbot_id=ids["bot_id"],  # type: ignore[arg-type]
                        expected_tenant_org_id=ids["org_id"],  # type: ignore[arg-type]
                        idempotency_key=idem,
                    )
                    await db.commit()
                    return res.action
                except (SessionAllowanceExhaustedError, SessionConcurrencyConflictError) as exc:
                    await db.rollback()
                    return type(exc).__name__

        outcomes = await asyncio.gather(
            worker(ids["conv1_id"], f"idem-{uuid.uuid4().hex}"),  # type: ignore[arg-type]
            worker(ids["conv2_id"], f"idem-{uuid.uuid4().hex}"),  # type: ignore[arg-type]
        )
        assert outcomes.count("created") == 1
        assert outcomes.count("SessionAllowanceExhaustedError") == 1

        # Refresh cannot be overwritten by stale expire_stale_session
        async with maker() as db:
            now = datetime.now(timezone.utc)
            res = await expire_stale_session(
                db,
                conversation_id=ids["conv1_id"],  # type: ignore[arg-type]
                expected_tenant_org_id=ids["org_id"],  # type: ignore[arg-type]
                now=now + timedelta(minutes=1),
            )
            await db.commit()
            assert res is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pg16_concurrent_final_prepaid_pack_unit_and_fifo() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL)  # type: ignore[arg-type]
    maker = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    try:
        # 0 monthly allowance, 1 unit in older pack, 0 units consumed yet
        async with maker() as setup_db:
            ids = await _seed_org_and_bot(setup_db, granted_sessions=0, pack_grants=(1,))

        async def worker(conv_id: uuid.UUID, idem: str) -> str:
            async with maker() as db:
                try:
                    res = await record_visitor_message_session(
                        db,
                        conversation_id=conv_id,
                        chatbot_id=ids["bot_id"],  # type: ignore[arg-type]
                        expected_tenant_org_id=ids["org_id"],  # type: ignore[arg-type]
                        idempotency_key=idem,
                    )
                    await db.commit()
                    return res.allowance_source
                except SessionAllowanceExhaustedError as exc:
                    await db.rollback()
                    return type(exc).__name__

        outcomes = await asyncio.gather(
            worker(ids["conv1_id"], f"pk-1-{uuid.uuid4().hex}"),  # type: ignore[arg-type]
            worker(ids["conv2_id"], f"pk-2-{uuid.uuid4().hex}"),  # type: ignore[arg-type]
        )
        assert outcomes.count("prepaid_pack") == 1
        assert outcomes.count("SessionAllowanceExhaustedError") == 1

        # FIFO ordering across 2 packs (older pack consumed before newer pack)
        async with maker() as setup_db:
            fifo_ids = await _seed_org_and_bot(setup_db, granted_sessions=0, pack_grants=(1, 2))
        pack_ids: list[uuid.UUID] = fifo_ids["pack_ids"]  # type: ignore[assignment]
        async with maker() as db:
            r1 = await record_visitor_message_session(
                db,
                conversation_id=fifo_ids["conv1_id"],  # type: ignore[arg-type]
                chatbot_id=fifo_ids["bot_id"],  # type: ignore[arg-type]
                expected_tenant_org_id=fifo_ids["org_id"],  # type: ignore[arg-type]
                idempotency_key=f"fifo-1-{uuid.uuid4().hex}",
            )
            r2 = await record_visitor_message_session(
                db,
                conversation_id=fifo_ids["conv2_id"],  # type: ignore[arg-type]
                chatbot_id=fifo_ids["bot_id"],  # type: ignore[arg-type]
                expected_tenant_org_id=fifo_ids["org_id"],  # type: ignore[arg-type]
                idempotency_key=f"fifo-2-{uuid.uuid4().hex}",
            )
            await db.commit()
            assert r1.session.prepaid_pack_id == pack_ids[0]
            assert r2.session.prepaid_pack_id == pack_ids[1]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pg16_same_idempotency_key_and_rollback_safety() -> None:
    engine = create_async_engine(POSTGRES_TEST_URL)  # type: ignore[arg-type]
    maker = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with maker() as setup_db:
            ids = await _seed_org_and_bot(setup_db, granted_sessions=2)

        # 1. Rollback leaves neither session nor entitlement deduction
        async with maker() as db:
            await record_visitor_message_session(
                db,
                conversation_id=ids["conv1_id"],  # type: ignore[arg-type]
                chatbot_id=ids["bot_id"],  # type: ignore[arg-type]
                expected_tenant_org_id=ids["org_id"],  # type: ignore[arg-type]
                idempotency_key="rollback-key-1",
            )
            await db.rollback()

        async with maker() as check_db:
            consumed = (
                await check_db.execute(
                    text("SELECT consumed_sessions FROM session_allowances WHERE id = :a"),
                    {"a": ids["allow_id"]},
                )
            ).scalar_one()
            assert consumed == 0

        # 2. Concurrent requests with the SAME idempotency key never double-consume
        shared_key = f"shared-idem-{uuid.uuid4().hex}"

        async def worker() -> tuple[str, bool]:
            async with maker() as db:
                res = await record_visitor_message_session(
                    db,
                    conversation_id=ids["conv1_id"],  # type: ignore[arg-type]
                    chatbot_id=ids["bot_id"],  # type: ignore[arg-type]
                    expected_tenant_org_id=ids["org_id"],  # type: ignore[arg-type]
                    idempotency_key=shared_key,
                )
                await db.commit()
                return res.action, res.session_consumed

        outcomes = await asyncio.gather(worker(), worker())
        assert sum(1 for o in outcomes if o[1]) == 1
        assert {o[0] for o in outcomes} == {"created", "replayed"}

        async with maker() as check_db:
            consumed_after = (
                await check_db.execute(
                    text("SELECT consumed_sessions FROM session_allowances WHERE id = :a"),
                    {"a": ids["allow_id"]},
                )
            ).scalar_one()
            assert consumed_after == 1
    finally:
        await engine.dispose()
