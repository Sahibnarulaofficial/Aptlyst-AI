"""Focused tests for Stage 3C.1.1.2 production provider isolation.

Proves production requests never skip entitlement-based provider resolution
or dispatch MockLLMProvider even when settings.llm_provider == "mock".
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import uuid
from unittest.mock import AsyncMock, patch

import pytest

from app.config import settings
from app.models.billing import OrganizationBillingPeriod
from app.schemas.conversation import GenerationStatus
from app.services.llm.anthropic import AnthropicProvider
from app.services.llm.entitlements import (
    BYOKProviderConfig,
    EntitlementBlockReason,
    InferenceEntitlementMode,
    OrganizationEntitlement,
    SUPPORTED_BYOK_PROVIDERS,
)
from app.services.llm.groq import GroqProvider
from app.services.llm.mock import MockLLMProvider
from app.services.llm.orchestrator import OrchestratorErrorCode, orchestrate_assistant_reply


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
    chatbot = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=org_id,
        instructions="You are helpful.",
    )
    visitor_msg = SimpleNamespace(
        id=uuid.uuid4(),
        conversation_id=conv_id,
        sender_type="visitor",
        content="Hello prod isolation",
        created_at=now,
        client_message_id="cli-prod-1",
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
async def test_production_with_global_mock_resolves_paid_byok_provider(monkeypatch) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    monkeypatch.setattr(settings, "llm_model", "mock-gpt-4o-mini")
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
    mock_resolver = AsyncMock(
        return_value=AnthropicProvider(api_key="sk-ant-prod-test", model_name="claude-sonnet-4")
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
        # Fails closed on missing pricing AFTER resolving the real BYOK provider
        res = await orchestrate_assistant_reply(
            _FakeDb([None, bp]),  # type: ignore[arg-type]
            chatbot=chatbot,  # type: ignore[arg-type]
            conversation_id=conv_id,
            visitor_message=visitor_msg,  # type: ignore[arg-type]
            expected_tenant_org_id=org_id,
            byok_config=ent.byok_config,
        )

    mock_resolver.assert_awaited_once()
    assert res.status == GenerationStatus.failed
    assert res.error_code == OrchestratorErrorCode.PRE_DISPATCH_FAILURE
    assert "claude" in (res.error_message or "")


@pytest.mark.asyncio
async def test_production_with_global_mock_resolves_trial_groq(monkeypatch) -> None:
    """Proves production + global mock resolves Groq for an entitled trial org.

    Uses a deliberately invalid global model name and asserts:
    - resolve_provider_for_entitlement is called with the trial entitlement.
    - The selected provider is GroqProvider with the authorized Groq model.
    - Global mock/BYOK resolvers are never invoked.
    """
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    monkeypatch.setattr(settings, "llm_model", "nonexistent-global-mock-model")
    org_id, conv_id, chatbot, visitor_msg, bp = _make_ctx()
    ent = OrganizationEntitlement(
        mode=InferenceEntitlementMode.TRIAL_GROQ,
        organization_id=org_id,
        permitted_providers=frozenset({"groq"}),
        is_trial=True,
    )
    resolved_groq = GroqProvider(api_key="gsk-test-prod", model_name="openai/gpt-oss-120b")
    mock_byok = AsyncMock()
    mock_global = AsyncMock()
    with (
        patch(
            "app.services.llm.orchestrator.resolve_organization_llm_entitlement",
            new=AsyncMock(return_value=ent),
        ),
        patch(
            "app.services.llm.orchestrator.resolve_provider_for_entitlement",
            return_value=resolved_groq,
        ) as mock_resolve_ent,
        patch(
            "app.services.llm.orchestrator.resolve_authorized_llm_provider",
            new=mock_byok,
        ),
        patch(
            "app.services.llm.orchestrator.get_llm_provider",
            new=mock_global,
        ),
    ):
        # Verify clean pre-dispatch rejection when context exceeds max_input_tokens
        # so no database write is needed while proving provider selection ran cleanly.
        visitor_msg.content = "x" * 100_000
        res = await orchestrate_assistant_reply(
            _FakeDb([None, bp]),  # type: ignore[arg-type]
            chatbot=chatbot,  # type: ignore[arg-type]
            conversation_id=conv_id,
            visitor_message=visitor_msg,  # type: ignore[arg-type]
            expected_tenant_org_id=org_id,
        )

    mock_resolve_ent.assert_called_once_with(ent, byok_provider_factory=None)
    mock_byok.assert_not_called()
    mock_global.assert_not_called()
    assert res.status == GenerationStatus.failed
    assert res.error_code == OrchestratorErrorCode.CONTEXT_BUDGET_EXCEEDED


@pytest.mark.asyncio
async def test_production_blocks_injected_mock_provider(monkeypatch) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    org_id, conv_id, chatbot, visitor_msg, bp = _make_ctx()
    ent = OrganizationEntitlement(
        mode=InferenceEntitlementMode.TRIAL_GROQ,
        organization_id=org_id,
        permitted_providers=frozenset({"groq", "mock"}),
        is_trial=True,
    )
    with patch(
        "app.services.llm.orchestrator.resolve_organization_llm_entitlement",
        new=AsyncMock(return_value=ent),
    ):
        res = await orchestrate_assistant_reply(
            _FakeDb([None, bp]),  # type: ignore[arg-type]
            chatbot=chatbot,  # type: ignore[arg-type]
            conversation_id=conv_id,
            visitor_message=visitor_msg,  # type: ignore[arg-type]
            provider=MockLLMProvider(model_name="mock-gpt-4o-mini", allow_in_production=True),
            expected_tenant_org_id=org_id,
        )

    assert res.status == GenerationStatus.failed
    assert res.error_code == OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED
    assert "Direct provider injection is not permitted in production" in (res.error_message or "")


@pytest.mark.asyncio
async def test_production_blocks_injected_provider_even_with_permitted_name(monkeypatch) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")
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
    with patch(
        "app.services.llm.orchestrator.resolve_organization_llm_entitlement",
        new=AsyncMock(return_value=ent),
    ):
        res = await orchestrate_assistant_reply(
            _FakeDb([None, bp]),  # type: ignore[arg-type]
            chatbot=chatbot,  # type: ignore[arg-type]
            conversation_id=conv_id,
            visitor_message=visitor_msg,  # type: ignore[arg-type]
            provider=AnthropicProvider(api_key="sk-ant-injected-bypass", model_name="claude-sonnet-4"),
            expected_tenant_org_id=org_id,
            byok_config=ent.byok_config,
        )

    assert res.status == GenerationStatus.failed
    assert res.error_code == OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED
    assert "Direct provider injection is not permitted in production" in (res.error_message or "")


@pytest.mark.asyncio
async def test_production_with_global_mock_blocks_entitlement_failure(monkeypatch) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")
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
        res = await orchestrate_assistant_reply(
            _FakeDb([None, bp]),  # type: ignore[arg-type]
            chatbot=chatbot,  # type: ignore[arg-type]
            conversation_id=conv_id,
            visitor_message=visitor_msg,  # type: ignore[arg-type]
            expected_tenant_org_id=org_id,
        )

    assert res.status == GenerationStatus.failed
    assert res.error_code == OrchestratorErrorCode.TRIAL_CREDITS_EXHAUSTED
    mock_resolver.assert_not_called()
