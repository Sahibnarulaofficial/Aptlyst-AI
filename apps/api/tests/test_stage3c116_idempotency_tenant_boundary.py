"""Regression tests for Stage 3C.1.1.6 idempotency replay tenant boundary.

Verifies the production security boundary executes BEFORE any DB lookup for
existing replies or tasks (query_count == 0 on invalid production calls).
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
import uuid

import pytest

from app.config import settings
from app.schemas.conversation import GenerationStatus
from app.services.llm.mock import MockLLMProvider
from app.services.llm.orchestrator import OrchestratorErrorCode, orchestrate_assistant_reply


class _ScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _CountingFakeDb:
    def __init__(self, responses):
        self._responses = list(responses)
        self.execute_count = 0

    async def execute(self, stmt):
        self.execute_count += 1
        if not self._responses:
            return _ScalarResult(None)
        return _ScalarResult(self._responses.pop(0))


def _make_ctx(bot_org_id=_SENTINEL if False else None, *, use_default: bool = True):
    org_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    chatbot = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=org_id if use_default else bot_org_id,
        instructions="You are helpful.",
    )
    visitor_msg = SimpleNamespace(
        id=uuid.uuid4(),
        conversation_id=conv_id,
        sender_type="visitor",
        content="Hello replay boundary",
        created_at=datetime.now(timezone.utc),
        client_message_id="cli-rb-1",
    )
    existing_reply = SimpleNamespace(
        id=uuid.uuid4(),
        conversation_id=conv_id,
        sender_type="assistant",
        content="Sensitive prior reply",
        created_at=datetime.now(timezone.utc),
        client_message_id=f"reply:{visitor_msg.id}",
    )
    existing_task = SimpleNamespace(id=uuid.uuid4())
    return org_id, conv_id, chatbot, visitor_msg, existing_reply, existing_task


@pytest.mark.asyncio
async def test_prod_missing_expected_tenant_blocks_before_replay_lookup(monkeypatch) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    _, conv_id, chatbot, visitor_msg, existing_reply, existing_task = _make_ctx()
    db = _CountingFakeDb([existing_reply, existing_task])

    res = await orchestrate_assistant_reply(
        db,  # type: ignore[arg-type]
        chatbot=chatbot,  # type: ignore[arg-type]
        conversation_id=conv_id,
        visitor_message=visitor_msg,  # type: ignore[arg-type]
        expected_tenant_org_id=None,
    )
    assert res.status == GenerationStatus.failed
    assert res.error_code == OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED
    assert res.reply_message is None
    assert res.is_idempotent_replay is False
    assert db.execute_count == 0


@pytest.mark.asyncio
async def test_prod_mismatched_tenant_blocks_before_replay_lookup(monkeypatch) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    org_id, conv_id, chatbot, visitor_msg, existing_reply, existing_task = _make_ctx()
    other_org_id = uuid.uuid4()
    db = _CountingFakeDb([existing_reply, existing_task])

    res = await orchestrate_assistant_reply(
        db,  # type: ignore[arg-type]
        chatbot=chatbot,  # type: ignore[arg-type]
        conversation_id=conv_id,
        visitor_message=visitor_msg,  # type: ignore[arg-type]
        expected_tenant_org_id=other_org_id,
    )
    assert res.status == GenerationStatus.failed
    assert res.error_code == OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED
    assert res.reply_message is None
    assert str(org_id) not in (res.error_message or "")
    assert str(other_org_id) not in (res.error_message or "")
    assert db.execute_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_bot_org", [None, "invalid-org"])
async def test_prod_invalid_chatbot_org_blocks_before_replay_lookup(
    monkeypatch, bad_bot_org
) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    org_id, conv_id, chatbot, visitor_msg, existing_reply, existing_task = _make_ctx(
        bad_bot_org, use_default=False
    )
    db = _CountingFakeDb([existing_reply, existing_task])

    res = await orchestrate_assistant_reply(
        db,  # type: ignore[arg-type]
        chatbot=chatbot,  # type: ignore[arg-type]
        conversation_id=conv_id,
        visitor_message=visitor_msg,  # type: ignore[arg-type]
        expected_tenant_org_id=org_id,
    )
    assert res.status == GenerationStatus.failed
    assert res.error_code == OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED
    assert res.reply_message is None
    assert db.execute_count == 0


@pytest.mark.asyncio
async def test_prod_direct_provider_injection_blocks_before_replay_lookup(monkeypatch) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    org_id, conv_id, chatbot, visitor_msg, existing_reply, existing_task = _make_ctx()
    db = _CountingFakeDb([existing_reply, existing_task])

    res = await orchestrate_assistant_reply(
        db,  # type: ignore[arg-type]
        chatbot=chatbot,  # type: ignore[arg-type]
        conversation_id=conv_id,
        visitor_message=visitor_msg,  # type: ignore[arg-type]
        provider=MockLLMProvider(model_name="mock-gpt-4o-mini", allow_in_production=True),
        expected_tenant_org_id=org_id,
    )
    assert res.status == GenerationStatus.failed
    assert res.error_code == OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED
    assert res.reply_message is None
    assert db.execute_count == 0


@pytest.mark.asyncio
async def test_prod_valid_matching_tenant_preserves_idempotent_replay(monkeypatch) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    org_id, conv_id, chatbot, visitor_msg, existing_reply, existing_task = _make_ctx()
    db = _CountingFakeDb([existing_reply, existing_task])

    res = await orchestrate_assistant_reply(
        db,  # type: ignore[arg-type]
        chatbot=chatbot,  # type: ignore[arg-type]
        conversation_id=conv_id,
        visitor_message=visitor_msg,  # type: ignore[arg-type]
        expected_tenant_org_id=org_id,
    )
    assert res.status == GenerationStatus.completed
    assert res.is_idempotent_replay is True
    assert res.reply_message is existing_reply
    assert res.task is existing_task
    assert db.execute_count == 2


@pytest.mark.asyncio
async def test_non_prod_idempotent_replay_unchanged(monkeypatch) -> None:
    monkeypatch.setattr(settings, "environment", "test")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    _, conv_id, chatbot, visitor_msg, existing_reply, existing_task = _make_ctx()
    db = _CountingFakeDb([existing_reply, existing_task])

    res = await orchestrate_assistant_reply(
        db,  # type: ignore[arg-type]
        chatbot=chatbot,  # type: ignore[arg-type]
        conversation_id=conv_id,
        visitor_message=visitor_msg,  # type: ignore[arg-type]
        expected_tenant_org_id=None,
    )
    assert res.status == GenerationStatus.completed
    assert res.is_idempotent_replay is True
    assert res.reply_message is existing_reply
    assert db.execute_count == 2
