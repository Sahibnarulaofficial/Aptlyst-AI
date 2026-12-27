"""Offline unit tests for Stage F.4.4 Session Accounting Service."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest
from sqlalchemy.exc import IntegrityError

from app.models.billing import OrganizationBillingPeriod
from app.models.conversation import Conversation, ConversationStatus
from app.models.runtime_config_and_sessions import (
    ConversationSession,
    PrepaidSessionPack,
    SessionAllowance,
)
from app.models.subscription import Subscription, SubscriptionStatus
from app.services.billing.session_accounting import (
    SESSION_INACTIVITY_WINDOW,
    SessionAccountingError,
    SessionAllowanceExhaustedError,
    SessionConcurrencyConflictError,
    SessionIdempotencyConflictError,
    SessionSubscriptionIneligibleError,
    SessionTenantError,
    expire_stale_session,
    record_visitor_message_session,
)


def _now() -> datetime:
    return datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)


def _conv(org_id: uuid.UUID, bot_id: uuid.UUID, conv_id: uuid.UUID | None = None) -> Conversation:
    return Conversation(
        id=conv_id or uuid.uuid4(),
        organization_id=org_id,
        chatbot_id=bot_id,
        visitor_id="visitor-1",
    )


def _bp(org_id: uuid.UUID, *, days: int = 30) -> OrganizationBillingPeriod:
    now = _now()
    return OrganizationBillingPeriod(
        id=uuid.uuid4(),
        organization_id=org_id,
        plan_tier="starter",
        monthly_token_quota=1_000_000,
        period_start=now - timedelta(days=1),
        period_end=now + timedelta(days=days),
        is_active=True,
        is_blocked=False,
    )


def _sub(
    org_id: uuid.UUID,
    status: SubscriptionStatus = SubscriptionStatus.active,
    *,
    env: str = "test",
) -> Subscription:
    now = _now()
    return Subscription(
        id=uuid.uuid4(),
        organization_id=org_id,
        plan_tier="starter",
        status=status,
        environment=env,
        current_period_start=now - timedelta(days=1),
        current_period_end=now + timedelta(days=30),
        created_at=now - timedelta(days=1),
    )


def _seq_db(results: list[list], *, flush_exc: Exception | None = None):
    queue = list(results)
    added: list = []

    async def _exec(_stmt):
        items = queue.pop(0)
        res = MagicMock()
        res.scalars.return_value.all.return_value = items
        res.scalar_one_or_none.return_value = items[0] if len(items) == 1 else None
        return res

    async def _flush():
        if flush_exc is not None:
            raise flush_exc

    db = MagicMock()
    db.execute = AsyncMock(side_effect=_exec)
    db.add = MagicMock(side_effect=lambda obj: added.append(obj))
    db.flush = AsyncMock(side_effect=_flush)
    return db, added


@pytest.mark.asyncio
async def test_first_message_consumes_included_allowance_before_prepaid_pack() -> None:
    org_id, bot_id = uuid.uuid4(), uuid.uuid4()
    conv = _conv(org_id, bot_id)
    bp = _bp(org_id)
    sub = _sub(org_id)
    allowance = SessionAllowance(
        id=uuid.uuid4(),
        organization_id=org_id,
        billing_period_id=bp.id,
        granted_sessions=2,
        consumed_sessions=1,
        status="active",
    )
    # Sequence: conv, idempotency, active_session, bp, subs, open_dispute, allowance
    db, added = _seq_db([[conv], [], [], [bp], [sub], [], [allowance]])

    res = await record_visitor_message_session(
        db,
        conversation_id=conv.id,
        chatbot_id=bot_id,
        expected_tenant_org_id=org_id,
        idempotency_key="sess:msg-1",
        now=_now(),
    )
    assert res.action == "created"
    assert res.allowance_source == "included_monthly"
    assert res.session_consumed is True
    assert allowance.consumed_sessions == 2
    assert res.session.expires_at == _now() + SESSION_INACTIVITY_WINDOW
    assert len(added) == 1


@pytest.mark.asyncio
async def test_exhausted_included_uses_fifo_prepaid_pack_and_marks_exhausted() -> None:
    org_id, bot_id = uuid.uuid4(), uuid.uuid4()
    conv = _conv(org_id, bot_id)
    bp = _bp(org_id)
    sub = _sub(org_id)
    allowance = SessionAllowance(
        id=uuid.uuid4(),
        organization_id=org_id,
        billing_period_id=bp.id,
        granted_sessions=5,
        consumed_sessions=5,
        status="active",
    )
    pack_old = PrepaidSessionPack(
        id=uuid.uuid4(),
        organization_id=org_id,
        purchase_reference="pack-1",
        granted_sessions=1,
        consumed_sessions=0,
        status="active",
        purchased_at=_now() - timedelta(days=5),
    )
    pack_new = PrepaidSessionPack(
        id=uuid.uuid4(),
        organization_id=org_id,
        purchase_reference="pack-2",
        granted_sessions=10,
        consumed_sessions=0,
        status="active",
        purchased_at=_now() - timedelta(days=1),
    )
    db, _ = _seq_db([[conv], [], [], [bp], [sub], [], [allowance], [pack_old, pack_new]])

    res = await record_visitor_message_session(
        db,
        conversation_id=conv.id,
        chatbot_id=bot_id,
        expected_tenant_org_id=org_id,
        idempotency_key="sess:msg-2",
        now=_now(),
    )
    assert res.allowance_source == "prepaid_pack"
    assert res.session.prepaid_pack_id == pack_old.id
    assert pack_old.consumed_sessions == 1
    assert pack_old.status == "exhausted"
    assert pack_new.consumed_sessions == 0


@pytest.mark.asyncio
async def test_active_session_monotonic_refresh_and_stale_expiry_replacement() -> None:
    org_id, bot_id = uuid.uuid4(), uuid.uuid4()
    conv = _conv(org_id, bot_id)
    now = _now()
    active = ConversationSession(
        id=uuid.uuid4(),
        organization_id=org_id,
        chatbot_id=bot_id,
        conversation_id=conv.id,
        billing_period_id=uuid.uuid4(),
        status="active",
        allowance_source="included_monthly",
        session_allowance_id=uuid.uuid4(),
        started_at=now - timedelta(minutes=10),
        last_visitor_activity_at=now - timedelta(minutes=5),
        expires_at=now + timedelta(minutes=25),
        idempotency_key="sess:first",
    )

    # Older timestamp does not regress last_visitor_activity_at
    db_old, _ = _seq_db([[conv], [], [active]])
    r_old = await record_visitor_message_session(
        db_old,
        conversation_id=conv.id,
        chatbot_id=bot_id,
        expected_tenant_org_id=org_id,
        idempotency_key="sess:older",
        now=now - timedelta(minutes=7),
    )
    assert r_old.action == "refreshed"
    assert r_old.session_consumed is False
    assert active.last_visitor_activity_at == now - timedelta(minutes=5)
    assert active.expires_at == now + timedelta(minutes=25)

    # Newer timestamp advances expiry by 30 minutes
    db_new, _ = _seq_db([[conv], [], [active]])
    later = now + timedelta(minutes=10)
    await record_visitor_message_session(
        db_new,
        conversation_id=conv.id,
        chatbot_id=bot_id,
        expected_tenant_org_id=org_id,
        idempotency_key="sess:newer",
        now=later,
    )
    assert active.last_visitor_activity_at == later
    assert active.expires_at == later + SESSION_INACTIVITY_WINDOW

    # expire_stale_session refuses to expire a refreshed active session
    db_keep, _ = _seq_db([[active]])
    assert await expire_stale_session(
        db_keep, conversation_id=conv.id, expected_tenant_org_id=org_id, now=later + timedelta(minutes=10)
    ) is None
    assert active.status == "active"

    # expire_stale_session expires once past 30-min boundary
    db_exp, _ = _seq_db([[active]])
    expired = await expire_stale_session(
        db_exp, conversation_id=conv.id, expected_tenant_org_id=org_id, now=later + timedelta(minutes=30)
    )
    assert expired is active and active.status == "expired"


@pytest.mark.asyncio
async def test_exhausted_inactive_cross_tenant_idempotency_and_concurrency() -> None:
    org_id, other_org, bot_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    conv = _conv(org_id, bot_id)
    bp = _bp(org_id)
    sub = _sub(org_id)

    # Exhausted monthly + no packs -> SessionAllowanceExhaustedError
    db_ex, _ = _seq_db([[conv], [], [], [bp], [sub], [], [], []])
    with pytest.raises(SessionAllowanceExhaustedError):
        await record_visitor_message_session(
            db_ex,
            conversation_id=conv.id,
            chatbot_id=bot_id,
            expected_tenant_org_id=org_id,
            idempotency_key="sess:exhausted",
            now=_now(),
        )

    # Inactive subscription blocks new sessions (even if packs exist)
    db_inact, _ = _seq_db([[conv], [], [], [bp], [_sub(org_id, SubscriptionStatus.canceled)]])
    with pytest.raises(SessionSubscriptionIneligibleError):
        await record_visitor_message_session(
            db_inact,
            conversation_id=conv.id,
            chatbot_id=bot_id,
            expected_tenant_org_id=org_id,
            idempotency_key="sess:inactive",
            now=_now(),
        )

    # Cross-org conversation denied
    db_xorg, _ = _seq_db([[]])
    with pytest.raises(SessionTenantError):
        await record_visitor_message_session(
            db_xorg,
            conversation_id=conv.id,
            chatbot_id=bot_id,
            expected_tenant_org_id=other_org,
            idempotency_key="sess:xorg",
            now=_now(),
        )

    # Idempotency conflict across conversations denied
    other_conv_session = ConversationSession(
        id=uuid.uuid4(),
        organization_id=org_id,
        chatbot_id=bot_id,
        conversation_id=uuid.uuid4(),
        billing_period_id=bp.id,
        status="active",
        allowance_source="included_monthly",
        session_allowance_id=uuid.uuid4(),
        started_at=_now(),
        last_visitor_activity_at=_now(),
        expires_at=_now() + SESSION_INACTIVITY_WINDOW,
        idempotency_key="sess:dup",
    )
    db_conf, _ = _seq_db([[conv], [other_conv_session]])
    with pytest.raises(SessionIdempotencyConflictError):
        await record_visitor_message_session(
            db_conf,
            conversation_id=conv.id,
            chatbot_id=bot_id,
            expected_tenant_org_id=org_id,
            idempotency_key="sess:dup",
            now=_now(),
        )

    # Concurrent active-session unique constraint race raises SessionConcurrencyConflictError
    allowance = SessionAllowance(
        id=uuid.uuid4(),
        organization_id=org_id,
        billing_period_id=bp.id,
        granted_sessions=5,
        consumed_sessions=0,
        status="active",
    )
    db_race, _ = _seq_db(
        [[conv], [], [], [bp], [sub], [], [allowance]],
        flush_exc=IntegrityError("dup", {}, Exception("uq_conversation_sessions_single_active")),
    )
    with pytest.raises(SessionConcurrencyConflictError):
        await record_visitor_message_session(
            db_race,
            conversation_id=conv.id,
            chatbot_id=bot_id,
            expected_tenant_org_id=org_id,
            idempotency_key="sess:race",
            now=_now(),
        )


@pytest.mark.asyncio
async def test_f441_replay_after_expiry_and_closed_conversation_rejected() -> None:
    org_id, bot_id = uuid.uuid4(), uuid.uuid4()
    conv = _conv(org_id, bot_id)
    now = _now()
    expired_session = ConversationSession(
        id=uuid.uuid4(),
        organization_id=org_id,
        chatbot_id=bot_id,
        conversation_id=conv.id,
        billing_period_id=uuid.uuid4(),
        status="expired",
        allowance_source="included_monthly",
        session_allowance_id=uuid.uuid4(),
        started_at=now - timedelta(hours=2),
        last_visitor_activity_at=now - timedelta(hours=2),
        expires_at=now - timedelta(minutes=90),
        idempotency_key="sess:expired-replay",
    )
    db_rep, _ = _seq_db([[conv], [expired_session]])
    res = await record_visitor_message_session(
        db_rep,
        conversation_id=conv.id,
        chatbot_id=bot_id,
        expected_tenant_org_id=org_id,
        idempotency_key="sess:expired-replay",
        now=now,
    )
    assert res.action == "replayed"
    assert res.replayed is True
    assert res.session_consumed is False
    assert res.session.status == "expired"

    closed_conv = Conversation(
        id=uuid.uuid4(),
        organization_id=org_id,
        chatbot_id=bot_id,
        visitor_id="visitor-1",
        status=ConversationStatus.closed,
    )
    db_closed, _ = _seq_db([[closed_conv]])
    with pytest.raises(SessionAccountingError, match="inactive conversation"):
        await record_visitor_message_session(
            db_closed,
            conversation_id=closed_conv.id,
            chatbot_id=bot_id,
            expected_tenant_org_id=org_id,
            idempotency_key="sess:closed",
            now=now,
        )
