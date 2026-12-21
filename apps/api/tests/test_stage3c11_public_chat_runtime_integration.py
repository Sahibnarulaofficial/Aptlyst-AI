"""Focused integration tests for Stage 3C.1.1 public chat & durable orchestrator wiring.

Uses mocked HTTP transports, patched DB session doubles, and zero live provider calls.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import uuid
from unittest.mock import AsyncMock, patch

import pytest

from app.api.public_chatbots import _execute_orchestrated_generation
from app.config import settings
from app.models.billing import OrganizationBillingPeriod
from app.schemas.conversation import GenerationStatus
from app.services.llm.base import LLMConfigurationError
from app.services.llm.entitlements import (
    BYOKProviderConfig,
    EntitlementBlockReason,
    InferenceEntitlementMode,
    OrganizationEntitlement,
    SUPPORTED_BYOK_PROVIDERS,
)
from app.services.llm.orchestrator import OrchestratorErrorCode, orchestrate_assistant_reply
from app.services.llm.anthropic import AnthropicProvider
from app.services.llm.gemini import GeminiProvider
from app.services.llm.openai import OpenAIProvider


class _ScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _FakeDb:
    def __init__(self, responses):
        self._responses = list(responses)

    async def execute(self, stmt):
        if not self._responses:
            return _ScalarResult(None)
        return _ScalarResult(self._responses.pop(0))


def _make_ctx():
    now = datetime.now(timezone.utc)
    org_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    msg_id = uuid.uuid4()
    chatbot = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=org_id,
        instructions="You are helpful.",
    )
    visitor_msg = SimpleNamespace(
        id=msg_id,
        conversation_id=conv_id,
        sender_type="visitor",
        content="Hello world",
        created_at=now,
        client_message_id="cli-1",
    )
    bp = OrganizationBillingPeriod(
        id=uuid.uuid4(),
        organization_id=org_id,
        plan_tier="pro",
        period_start=now - timedelta(days=1),
        period_end=now + timedelta(days=29),
        monthly_token_quota=100_000,
        tokens_used=0,
        tokens_reserved=0,
        cost_micros_used=0,
        cost_micros_reserved=0,
        is_active=True,
        is_blocked=False,
    )
    return org_id, conv_id, chatbot, visitor_msg, bp


@pytest.mark.asyncio
async def test_public_chat_passes_server_loaded_chatbot_org_id(monkeypatch) -> None:
    monkeypatch.setattr(settings, "llm_provider", "groq")
    org_id, conv_id, chatbot, visitor_msg, _ = _make_ctx()
    captured = {}

    async def fake_orch(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            status=GenerationStatus.failed,
            reply_message=None,
            error_code=OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED,
            error_message="Internal detail with sk-secret-should-not-leak",
        )

    with patch("app.api.public_chatbots.orchestrate_assistant_reply", side_effect=fake_orch):
        resp = await _execute_orchestrated_generation(
            db=_FakeDb([]),  # type: ignore[arg-type]
            chatbot=chatbot,  # type: ignore[arg-type]
            conversation_id=conv_id,
            visitor_message=visitor_msg,  # type: ignore[arg-type]
        )

    assert captured["expected_tenant_org_id"] == org_id
    assert resp.generation_status == GenerationStatus.failed
    assert resp.assistant_reply is None
    assert "sk-secret-should-not-leak" not in (resp.generation_error or "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider_name,adapter_cls,model_name",
    [
        ("openai", OpenAIProvider, "gpt-4o-mini"),
        ("gemini", GeminiProvider, "gemini-2.0-flash"),
        ("claude", AnthropicProvider, "claude-sonnet-4"),
    ],
)
async def test_orchestrator_uses_async_provider_factory_for_paid_byok(
    monkeypatch,
    provider_name: str,
    adapter_cls: type,
    model_name: str,
) -> None:
    monkeypatch.setattr(settings, "llm_provider", "groq")
    monkeypatch.setattr(settings, "llm_model", "openai/gpt-oss-120b")
    org_id, conv_id, chatbot, visitor_msg, bp = _make_ctx()

    ent = OrganizationEntitlement(
        mode=InferenceEntitlementMode.PAID_BYOK,
        organization_id=org_id,
        permitted_providers=SUPPORTED_BYOK_PROVIDERS,
        is_paid=True,
        byok_config=BYOKProviderConfig(
            provider_name=provider_name,
            model_name=model_name,
            has_valid_key=True,
        ),
    )

    mock_resolver = AsyncMock(
        return_value=adapter_cls(api_key=f"sk-test-{provider_name}", model_name=model_name)
    )
    with (
        patch(
            "app.services.llm.orchestrator.resolve_organization_llm_entitlement",
            new=AsyncMock(return_value=ent),
        ),
        patch(
            "app.services.llm.orchestrator.resolve_authorized_llm_provider",
            new=mock_resolver,
        ),
    ):
        # Stop right after Phase 4b by returning None for GenerationTask and triggering clean AttributeError/stop
        db = _FakeDb([None, bp, None])
        with pytest.raises(Exception):
            await orchestrate_assistant_reply(
                db,  # type: ignore[arg-type]
                chatbot=chatbot,  # type: ignore[arg-type]
                conversation_id=conv_id,
                visitor_message=visitor_msg,  # type: ignore[arg-type]
                expected_tenant_org_id=org_id,
                byok_config=ent.byok_config,
            )

    mock_resolver.assert_awaited_once()
    assert mock_resolver.call_args.kwargs["expected_organization_id"] == org_id
    assert mock_resolver.call_args.kwargs["entitlement"] == ent


@pytest.mark.asyncio
async def test_orchestrator_returns_byok_not_configured_when_async_resolver_fails(monkeypatch) -> None:
    monkeypatch.setattr(settings, "llm_provider", "groq")
    monkeypatch.setattr(settings, "llm_model", "openai/gpt-oss-120b")
    org_id, conv_id, chatbot, visitor_msg, bp = _make_ctx()

    ent = OrganizationEntitlement(
        mode=InferenceEntitlementMode.PAID_BYOK,
        organization_id=org_id,
        permitted_providers=SUPPORTED_BYOK_PROVIDERS,
        is_paid=True,
        byok_config=BYOKProviderConfig(
            provider_name="claude",
            model_name="claude-sonnet-4",
            has_valid_key=True,
        ),
    )

    with (
        patch(
            "app.services.llm.orchestrator.resolve_organization_llm_entitlement",
            new=AsyncMock(return_value=ent),
        ),
        patch(
            "app.services.llm.orchestrator.resolve_authorized_llm_provider",
            new=AsyncMock(side_effect=LLMConfigurationError("No active validated BYOK credential found.")),
        ),
    ):
        result = await orchestrate_assistant_reply(
            _FakeDb([None, bp]),  # type: ignore[arg-type]
            chatbot=chatbot,  # type: ignore[arg-type]
            conversation_id=conv_id,
            visitor_message=visitor_msg,  # type: ignore[arg-type]
            expected_tenant_org_id=org_id,
            byok_config=ent.byok_config,
        )

    assert result.status == GenerationStatus.failed
    assert result.error_code == OrchestratorErrorCode.BYOK_NOT_CONFIGURED
    assert "No active validated BYOK credential found." in (result.error_message or "")


@pytest.mark.asyncio
async def test_orchestrator_blocks_entitlement_failure_without_calling_provider_factory(monkeypatch) -> None:
    monkeypatch.setattr(settings, "llm_provider", "groq")
    monkeypatch.setattr(settings, "llm_model", "openai/gpt-oss-120b")
    org_id, conv_id, chatbot, visitor_msg, bp = _make_ctx()

    blocked = OrganizationEntitlement(
        mode=InferenceEntitlementMode.BLOCKED,
        organization_id=org_id,
        block_reason=EntitlementBlockReason.TRIAL_CREDITS_EXHAUSTED,
        message="Trial credits exhausted.",
    )
    mock_resolver = AsyncMock()
    with (
        patch(
            "app.services.llm.orchestrator.resolve_organization_llm_entitlement",
            new=AsyncMock(return_value=blocked),
        ),
        patch(
            "app.services.llm.orchestrator.resolve_authorized_llm_provider",
            new=mock_resolver,
        ),
    ):
        result = await orchestrate_assistant_reply(
            _FakeDb([None, bp]),  # type: ignore[arg-type]
            chatbot=chatbot,  # type: ignore[arg-type]
            conversation_id=conv_id,
            visitor_message=visitor_msg,  # type: ignore[arg-type]
            expected_tenant_org_id=org_id,
        )

    assert result.status == GenerationStatus.failed
    assert result.error_code == OrchestratorErrorCode.TRIAL_CREDITS_EXHAUSTED
    mock_resolver.assert_not_called()
