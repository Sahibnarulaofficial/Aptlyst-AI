"""Tests for Stage 3C.1.1.5 authoritative trial Groq model & mandatory prod tenant context.

Uses the real resolve_provider_for_entitlement() implementation (not mocked).
Zero live provider calls or production credentials.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import uuid
from unittest.mock import AsyncMock, patch

from pydantic import SecretStr
import pytest

from app.config import settings
from app.models.billing import OrganizationBillingPeriod
from app.schemas.conversation import GenerationStatus
from app.services.billing.pricing import GROQ_GPT_OSS_120B_PRICING
from app.services.llm import entitlements as entitlements_mod
from app.services.llm.base import LLMConfigurationError
from app.services.llm.entitlements import (
    AUTHORITATIVE_TRIAL_GROQ_MODEL,
    EntitlementBlockReason,
    InferenceEntitlementMode,
    OrganizationEntitlement,
    resolve_provider_for_entitlement,
)
from app.services.llm.groq import GroqProvider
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


def _make_ctx(bot_org_id=None):
    now = datetime.now(timezone.utc)
    org_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    chatbot = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=org_id if bot_org_id is _SENTINEL else bot_org_id,
        instructions="You are helpful.",
    )
    visitor_msg = SimpleNamespace(
        id=uuid.uuid4(),
        conversation_id=conv_id,
        sender_type="visitor",
        content="Hello tenant context",
        created_at=now,
        client_message_id="cli-tc-1",
    )
    bp = OrganizationBillingPeriod(
        id=uuid.uuid4(),
        organization_id=org_id,
        plan_tier="free",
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


_SENTINEL = object()


# =============================================================================
# A. Authoritative Trial Groq Model (real resolver, not patched)
# =============================================================================


def test_real_resolver_ignores_invalid_global_model_and_selects_authoritative_groq(monkeypatch) -> None:
    monkeypatch.setattr(settings, "groq_api_key", SecretStr("gsk-test-trial-key"))
    monkeypatch.setattr(settings, "llm_model", "nonexistent-global-mock-model")

    ent = OrganizationEntitlement(
        mode=InferenceEntitlementMode.TRIAL_GROQ,
        organization_id=uuid.uuid4(),
        permitted_providers=frozenset({"groq"}),
        is_trial=True,
    )
    provider = resolve_provider_for_entitlement(ent)
    assert isinstance(provider, GroqProvider)
    assert provider.model_name == AUTHORITATIVE_TRIAL_GROQ_MODEL
    assert provider.model_name == GROQ_GPT_OSS_120B_PRICING.model_name
    assert provider.model_name != "nonexistent-global-mock-model"


def test_real_resolver_fails_closed_when_authoritative_trial_model_missing(monkeypatch) -> None:
    monkeypatch.setattr(settings, "groq_api_key", SecretStr("gsk-test-trial-key"))
    monkeypatch.setattr(entitlements_mod, "AUTHORITATIVE_TRIAL_GROQ_MODEL", "   ")

    ent = OrganizationEntitlement(
        mode=InferenceEntitlementMode.TRIAL_GROQ,
        organization_id=uuid.uuid4(),
        permitted_providers=frozenset({"groq"}),
        is_trial=True,
    )
    with pytest.raises(LLMConfigurationError, match="Authoritative trial Groq model"):
        resolve_provider_for_entitlement(ent)


# =============================================================================
# B. Mandatory Production Tenant Context
# =============================================================================


@pytest.mark.asyncio
async def test_production_rejects_missing_expected_tenant_org_id(monkeypatch) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    _, conv_id, chatbot, visitor_msg, _ = _make_ctx(bot_org_id=_SENTINEL)
    mock_cred = AsyncMock()
    with patch("app.services.llm.orchestrator.resolve_authorized_llm_provider", new=mock_cred):
        res = await orchestrate_assistant_reply(
            _FakeDb([None]),  # type: ignore[arg-type]
            chatbot=chatbot,  # type: ignore[arg-type]
            conversation_id=conv_id,
            visitor_message=visitor_msg,  # type: ignore[arg-type]
            expected_tenant_org_id=None,
        )
    assert res.status == GenerationStatus.failed
    assert res.error_code == OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED
    assert "Trusted tenant organization context is required" in (res.error_message or "")
    mock_cred.assert_not_called()


@pytest.mark.asyncio
async def test_production_rejects_mismatched_expected_tenant_org_id(monkeypatch) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    org_id, conv_id, chatbot, visitor_msg, _ = _make_ctx(bot_org_id=_SENTINEL)
    other_org_id = uuid.uuid4()
    mock_cred = AsyncMock()
    with patch("app.services.llm.orchestrator.resolve_authorized_llm_provider", new=mock_cred):
        res = await orchestrate_assistant_reply(
            _FakeDb([None]),  # type: ignore[arg-type]
            chatbot=chatbot,  # type: ignore[arg-type]
            conversation_id=conv_id,
            visitor_message=visitor_msg,  # type: ignore[arg-type]
            expected_tenant_org_id=other_org_id,
        )
    assert res.status == GenerationStatus.failed
    assert res.error_code == OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED
    assert str(org_id) not in (res.error_message or "")
    assert str(other_org_id) not in (res.error_message or "")
    mock_cred.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_bot_org", [None, "not-a-uuid"])
async def test_production_rejects_missing_or_invalid_chatbot_org_id(
    monkeypatch, bad_bot_org
) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    org_id, conv_id, chatbot, visitor_msg, _ = _make_ctx(bot_org_id=bad_bot_org)
    res = await orchestrate_assistant_reply(
        _FakeDb([None]),  # type: ignore[arg-type]
        chatbot=chatbot,  # type: ignore[arg-type]
        conversation_id=conv_id,
        visitor_message=visitor_msg,  # type: ignore[arg-type]
        expected_tenant_org_id=org_id,
    )
    assert res.status == GenerationStatus.failed
    assert res.error_code == OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED
    assert "Persisted chatbot organization context" in (res.error_message or "")


@pytest.mark.asyncio
async def test_production_valid_matching_tenant_proceeds_to_entitlement_resolution(monkeypatch) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "llm_provider", "mock")
    org_id, conv_id, chatbot, visitor_msg, bp = _make_ctx(bot_org_id=_SENTINEL)
    blocked = OrganizationEntitlement(
        mode=InferenceEntitlementMode.BLOCKED,
        organization_id=org_id,
        block_reason=EntitlementBlockReason.TRIAL_CREDITS_UNKNOWN,
        message="Trial credit status unknown.",
    )
    mock_ent = AsyncMock(return_value=blocked)
    with patch("app.services.llm.orchestrator.resolve_organization_llm_entitlement", new=mock_ent):
        res = await orchestrate_assistant_reply(
            _FakeDb([None, bp]),  # type: ignore[arg-type]
            chatbot=chatbot,  # type: ignore[arg-type]
            conversation_id=conv_id,
            visitor_message=visitor_msg,  # type: ignore[arg-type]
            expected_tenant_org_id=org_id,
        )
    mock_ent.assert_awaited_once()
    assert mock_ent.call_args.kwargs["organization_id"] == chatbot.organization_id
    assert mock_ent.call_args.kwargs["expected_tenant_org_id"] == chatbot.organization_id
    assert res.status == GenerationStatus.failed
    assert res.error_code == OrchestratorErrorCode.PROVIDER_ENTITLEMENT_BLOCKED
