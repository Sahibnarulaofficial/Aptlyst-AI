"""Focused tests for Stage 3C.1.1.1 BYOK pricing integrity & public runtime gate.

Zero live provider calls or production credentials.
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
from app.services.billing.pricing import (
    DEV_MOCK_PRICING_VERSION,
    GROQ_PRICING_VERSION,
    ModelPricing,
)
from app.services.llm.anthropic import AnthropicProvider
from app.services.llm.entitlements import (
    BYOKProviderConfig,
    InferenceEntitlementMode,
    OrganizationEntitlement,
    SUPPORTED_BYOK_PROVIDERS,
)
from app.services.llm.gemini import GeminiProvider
from app.services.llm.openai import OpenAIProvider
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
        content="Hello pricing integrity",
        created_at=now,
        client_message_id="cli-pi-1",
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
@pytest.mark.parametrize(
    "provider_name,adapter_cls,model_name",
    [
        ("openai", OpenAIProvider, "gpt-4o-mini"),
        ("gemini", GeminiProvider, "gemini-2.0-flash"),
        ("claude", AnthropicProvider, "claude-sonnet-4"),
    ],
)
async def test_paid_byok_missing_pricing_fails_closed_before_reservation(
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

    with (
        patch(
            "app.services.llm.orchestrator.resolve_organization_llm_entitlement",
            new=AsyncMock(return_value=ent),
        ),
        patch(
            "app.services.llm.orchestrator.resolve_authorized_llm_provider",
            new=AsyncMock(
                return_value=adapter_cls(api_key=f"sk-test-{provider_name}", model_name=model_name)
            ),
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
    assert result.error_code == OrchestratorErrorCode.PRE_DISPATCH_FAILURE
    assert provider_name in (result.error_message or "")
    assert model_name in (result.error_message or "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_pricing",
    [
        ModelPricing(
            model_name="claude-sonnet-4",
            pricing_version=GROQ_PRICING_VERSION,
            input_rate_micros_per_million=100_000,
            output_rate_micros_per_million=200_000,
            max_input_tokens=10_000,
            max_output_tokens=2_000,
        ),
        ModelPricing(
            model_name="mock-gpt-4o-mini",
            pricing_version=DEV_MOCK_PRICING_VERSION,
            input_rate_micros_per_million=100_000,
            output_rate_micros_per_million=200_000,
            max_input_tokens=10_000,
            max_output_tokens=2_000,
        ),
        ModelPricing(
            model_name="wrong-other-model",
            pricing_version="test-byok-v1",
            input_rate_micros_per_million=100_000,
            output_rate_micros_per_million=200_000,
            max_input_tokens=10_000,
            max_output_tokens=2_000,
        ),
    ],
)
async def test_paid_byok_wrong_provider_or_model_pricing_fails_closed(
    monkeypatch,
    bad_pricing: ModelPricing,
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
            new=AsyncMock(
                return_value=AnthropicProvider(api_key="sk-ant-test", model_name="claude-sonnet-4")
            ),
        ),
    ):
        result = await orchestrate_assistant_reply(
            _FakeDb([None, bp]),  # type: ignore[arg-type]
            chatbot=chatbot,  # type: ignore[arg-type]
            conversation_id=conv_id,
            visitor_message=visitor_msg,  # type: ignore[arg-type]
            pricing=bad_pricing,
            expected_tenant_org_id=org_id,
            byok_config=ent.byok_config,
        )

    assert result.status == GenerationStatus.failed
    assert result.error_code == OrchestratorErrorCode.PRE_DISPATCH_FAILURE


@pytest.mark.asyncio
async def test_public_runtime_enforces_entitlements_in_production_even_if_mock_set(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    org_id, conv_id, chatbot, visitor_msg, _ = _make_ctx()
    captured = {}

    async def fake_orch(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            status=GenerationStatus.failed,
            reply_message=None,
            error_code=OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED,
            error_message="blocked",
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
