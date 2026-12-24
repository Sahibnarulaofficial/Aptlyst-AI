"""Public-route tenant provenance regression tests (Stages 3C.1.1.7 & 3C.1.1.8).

Proves create_visitor_message derives expected_tenant_org_id strictly from the
persisted Chatbot record loaded by bot_id, and never from client-supplied data.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import uuid
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException, Response
import pytest

from app.api.public_chatbots import create_visitor_message
from app.auth.visitor_session import VisitorSession
from app.config import settings
from app.models.chatbot import ChatbotStatus
from app.models.conversation import ConversationStatus
from app.schemas.conversation import GenerationStatus, VisitorMessageCreate
from app.services.llm.orchestrator import OrchestratorErrorCode


class _ScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _RouteFakeDb:
    def __init__(self, execute_results):
        self._execute_results = list(execute_results)
        self.added = []

    async def execute(self, stmt):
        if not self._execute_results:
            return _ScalarResult(None)
        return _ScalarResult(self._execute_results.pop(0))

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        return None

    async def refresh(self, obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        if getattr(obj, "created_at", None) is None:
            obj.created_at = datetime.now(timezone.utc)


def _make_request(*, extra_headers: dict[str, str] | None = None):
    headers = {"content-type": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    return SimpleNamespace(
        headers=headers,
        client=SimpleNamespace(host="127.0.0.1"),
        body=AsyncMock(return_value=b'{"content":"hello"}'),
    )


def test_visitor_message_create_schema_exposes_no_organization_id() -> None:
    fields = set(VisitorMessageCreate.model_fields.keys())
    assert "organization_id" not in fields
    assert "tenant_id" not in fields
    assert "org_id" not in fields
    assert "provider" not in fields
    assert "model" not in fields


@pytest.mark.asyncio
async def test_public_route_passes_persisted_chatbot_org_id_ignoring_spoofed_headers(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")

    real_org_id = uuid.uuid4()
    attacker_org_id = uuid.uuid4()
    bot_id = uuid.uuid4()
    conv_id = uuid.uuid4()

    bot = SimpleNamespace(
        id=bot_id,
        organization_id=real_org_id,
        status=ChatbotStatus.active,
        instructions="Helpful assistant.",
    )
    conv = SimpleNamespace(
        id=conv_id,
        organization_id=real_org_id,
        chatbot_id=bot_id,
        status=ConversationStatus.active,
    )
    session = VisitorSession(
        bot_id=bot_id,
        conversation_id=conv_id,
        visitor_id="vis_1",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    db = _RouteFakeDb([bot, conv])
    captured: dict = {}

    async def fake_orch(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            status=GenerationStatus.failed,
            reply_message=None,
            error_code=OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED,
            error_message="blocked",
        )

    with (
        patch("app.api.public_chatbots.check_rate_limit", new=AsyncMock()),
        patch("app.api.public_chatbots.orchestrate_assistant_reply", side_effect=fake_orch),
    ):
        resp = await create_visitor_message(
            bot_id=bot_id,
            conversation_id=conv_id,
            body=VisitorMessageCreate(content="Hello route provenance"),
            request=_make_request(
                extra_headers={
                    "x-organization-id": str(attacker_org_id),
                    "x-tenant-id": str(attacker_org_id),
                }
            ),  # type: ignore[arg-type]
            response=Response(),
            db=db,  # type: ignore[arg-type]
            session=session,
        )

    assert captured["chatbot"].id == bot_id
    assert captured["chatbot"].organization_id == real_org_id
    assert captured["expected_tenant_org_id"] == real_org_id
    assert captured["expected_tenant_org_id"] != attacker_org_id
    assert resp.generation_status == GenerationStatus.failed


@pytest.mark.asyncio
async def test_public_route_missing_or_inactive_bot_never_invokes_orchestrator(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    bot_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    session = VisitorSession(
        bot_id=bot_id,
        conversation_id=conv_id,
        visitor_id="vis_1",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    mock_orch = AsyncMock()

    with (
        patch("app.api.public_chatbots.check_rate_limit", new=AsyncMock()),
        patch("app.api.public_chatbots.orchestrate_assistant_reply", new=mock_orch),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await create_visitor_message(
                bot_id=bot_id,
                conversation_id=conv_id,
                body=VisitorMessageCreate(content="Should 404"),
                request=_make_request(),  # type: ignore[arg-type]
                response=Response(),
                db=_RouteFakeDb([None]),  # type: ignore[arg-type]
                session=session,
            )

    assert exc_info.value.status_code == 404
    mock_orch.assert_not_called()


@pytest.mark.asyncio
async def test_public_route_mismatched_conversation_never_invokes_orchestrator(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    bot_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    bot = SimpleNamespace(
        id=bot_id,
        organization_id=uuid.uuid4(),
        status=ChatbotStatus.active,
        instructions="Helpful assistant.",
    )
    session = VisitorSession(
        bot_id=bot_id,
        conversation_id=conv_id,
        visitor_id="vis_1",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    mock_orch = AsyncMock()

    with (
        patch("app.api.public_chatbots.check_rate_limit", new=AsyncMock()),
        patch("app.api.public_chatbots.orchestrate_assistant_reply", new=mock_orch),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await create_visitor_message(
                bot_id=bot_id,
                conversation_id=conv_id,
                body=VisitorMessageCreate(content="Cross conv attempt"),
                request=_make_request(),  # type: ignore[arg-type]
                response=Response(),
                db=_RouteFakeDb([bot, None]),  # type: ignore[arg-type]
                session=session,
            )

    assert exc_info.value.status_code == 404
    mock_orch.assert_not_called()


# =============================================================================
# Stage 3C.1.1.8 — Statement-Aware Negative Cases (A–D)
# =============================================================================


@pytest.mark.asyncio
async def test_public_route_ignores_spoofed_org_fields_in_request_body(monkeypatch) -> None:
    """Test A: extra client-supplied organization_id/tenant_id/org_id cannot override persisted bot org."""
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")

    real_org_id = uuid.uuid4()
    attacker_org_id = uuid.uuid4()
    bot_id = uuid.uuid4()
    conv_id = uuid.uuid4()

    parsed_body = VisitorMessageCreate.model_validate(
        {
            "content": "Attempt body spoof",
            "organization_id": str(attacker_org_id),
            "tenant_id": str(attacker_org_id),
            "org_id": str(attacker_org_id),
        }
    )
    assert not hasattr(parsed_body, "organization_id")
    assert not hasattr(parsed_body, "tenant_id")
    assert not hasattr(parsed_body, "org_id")

    bot = SimpleNamespace(
        id=bot_id,
        organization_id=real_org_id,
        status=ChatbotStatus.active,
        instructions="Helpful assistant.",
    )
    conv = SimpleNamespace(
        id=conv_id,
        organization_id=real_org_id,
        chatbot_id=bot_id,
        status=ConversationStatus.active,
    )
    session = VisitorSession(
        bot_id=bot_id,
        conversation_id=conv_id,
        visitor_id="vis_1",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    captured: dict = {}

    async def fake_orch(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            status=GenerationStatus.failed,
            reply_message=None,
            error_code=OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED,
            error_message="blocked",
        )

    with (
        patch("app.api.public_chatbots.check_rate_limit", new=AsyncMock()),
        patch("app.api.public_chatbots.orchestrate_assistant_reply", side_effect=fake_orch),
    ):
        resp = await create_visitor_message(
            bot_id=bot_id,
            conversation_id=conv_id,
            body=parsed_body,
            request=_make_request(),  # type: ignore[arg-type]
            response=Response(),
            db=_RouteFakeDb([bot, conv]),  # type: ignore[arg-type]
            session=session,
        )

    assert captured["chatbot"].organization_id == real_org_id
    assert captured["expected_tenant_org_id"] == real_org_id
    assert captured["expected_tenant_org_id"] != attacker_org_id
    assert resp.generation_status == GenerationStatus.failed


@pytest.mark.asyncio
async def test_public_route_inactive_chatbot_query_predicate_blocks_orchestrator(
    monkeypatch,
) -> None:
    """Test B: statement-aware check that inactive chatbot query filters on id AND status == active."""
    monkeypatch.setattr(settings, "environment", "production")
    bot_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    inactive_bot = SimpleNamespace(
        id=bot_id,
        organization_id=uuid.uuid4(),
        status=ChatbotStatus.inactive,
        instructions="Inactive bot.",
    )
    seen_statements: list[str] = []

    class _StatementAwareBotDb:
        async def execute(self, stmt):
            compiled = stmt.compile()
            sql = str(compiled)
            params = compiled.params
            seen_statements.append(sql)
            assert "FROM chatbots" in sql
            assert "chatbots.id" in sql
            assert "chatbots.status" in sql
            assert bot_id in params.values()
            assert ChatbotStatus.active in params.values()
            if inactive_bot.status == ChatbotStatus.active:
                return _ScalarResult(inactive_bot)
            return _ScalarResult(None)

    session = VisitorSession(
        bot_id=bot_id,
        conversation_id=conv_id,
        visitor_id="vis_1",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    mock_orch = AsyncMock()

    with (
        patch("app.api.public_chatbots.check_rate_limit", new=AsyncMock()),
        patch("app.api.public_chatbots.orchestrate_assistant_reply", new=mock_orch),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await create_visitor_message(
                bot_id=bot_id,
                conversation_id=conv_id,
                body=VisitorMessageCreate(content="Hello inactive bot"),
                request=_make_request(),  # type: ignore[arg-type]
                response=Response(),
                db=_StatementAwareBotDb(),  # type: ignore[arg-type]
                session=session,
            )

    assert exc_info.value.status_code == 404
    assert len(seen_statements) == 1
    mock_orch.assert_not_called()


@pytest.mark.asyncio
async def test_public_route_conversation_from_other_chatbot_query_predicate_blocks_orchestrator(
    monkeypatch,
) -> None:
    """Test C: statement-aware check that conversation query filters on BOTH id AND chatbot_id."""
    monkeypatch.setattr(settings, "environment", "production")
    requested_bot_id = uuid.uuid4()
    other_bot_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    active_bot = SimpleNamespace(
        id=requested_bot_id,
        organization_id=uuid.uuid4(),
        status=ChatbotStatus.active,
        instructions="Active bot.",
    )
    other_bot_conv = SimpleNamespace(
        id=conv_id,
        organization_id=uuid.uuid4(),
        chatbot_id=other_bot_id,
        status=ConversationStatus.active,
    )
    checked_conv_query = False

    class _StatementAwareConvDb:
        async def execute(self, stmt):
            nonlocal checked_conv_query
            compiled = stmt.compile()
            sql = str(compiled)
            params = compiled.params
            if "FROM chatbots" in sql:
                return _ScalarResult(active_bot)
            if "FROM conversations" in sql:
                checked_conv_query = True
                assert "conversations.id" in sql
                assert "conversations.chatbot_id" in sql
                assert conv_id in params.values()
                assert requested_bot_id in params.values()
                if other_bot_conv.chatbot_id == requested_bot_id:
                    return _ScalarResult(other_bot_conv)
                return _ScalarResult(None)
            raise AssertionError(f"Unexpected SQL: {sql}")

    session = VisitorSession(
        bot_id=requested_bot_id,
        conversation_id=conv_id,
        visitor_id="vis_1",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    mock_orch = AsyncMock()

    with (
        patch("app.api.public_chatbots.check_rate_limit", new=AsyncMock()),
        patch("app.api.public_chatbots.orchestrate_assistant_reply", new=mock_orch),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await create_visitor_message(
                bot_id=requested_bot_id,
                conversation_id=conv_id,
                body=VisitorMessageCreate(content="Cross-bot conv attempt"),
                request=_make_request(),  # type: ignore[arg-type]
                response=Response(),
                db=_StatementAwareConvDb(),  # type: ignore[arg-type]
                session=session,
            )

    assert exc_info.value.status_code == 404
    assert checked_conv_query is True
    mock_orch.assert_not_called()


@pytest.mark.asyncio
async def test_public_route_null_persisted_org_id_rejected_by_production_orchestrator(
    monkeypatch,
) -> None:
    """Test D: active chatbot with null persisted organization_id fails closed at Phase 0 boundary."""
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    bot_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    bot_with_null_org = SimpleNamespace(
        id=bot_id,
        organization_id=None,
        status=ChatbotStatus.active,
        instructions="Broken org bot.",
    )
    conv = SimpleNamespace(
        id=conv_id,
        organization_id=None,
        chatbot_id=bot_id,
        status=ConversationStatus.active,
    )
    session = VisitorSession(
        bot_id=bot_id,
        conversation_id=conv_id,
        visitor_id="vis_1",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    db = _RouteFakeDb([bot_with_null_org, conv])
    mock_cred = AsyncMock()

    with (
        patch("app.api.public_chatbots.check_rate_limit", new=AsyncMock()),
        patch("app.services.llm.orchestrator.resolve_authorized_llm_provider", new=mock_cred),
    ):
        resp = await create_visitor_message(
            bot_id=bot_id,
            conversation_id=conv_id,
            body=VisitorMessageCreate(content="Null org test"),
            request=_make_request(),  # type: ignore[arg-type]
            response=Response(),
            db=db,  # type: ignore[arg-type]
            session=session,
        )

    assert resp.generation_status == GenerationStatus.failed
    assert resp.assistant_reply is None
    mock_cred.assert_not_called()
