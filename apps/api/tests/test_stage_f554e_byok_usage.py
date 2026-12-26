"""Offline unit tests for Stage F.5.5.4E BYOK usage & attribution persistence."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest

from app.models.byok_usage_record import ByokUsageRecord
from app.services.billing.byok_usage import (
    BYOK_BILLING_MODE,
    BYOK_PROVIDER_COST_STATUS,
    ByokUsageTenantError,
    ByokUsageValidationError,
    _extract_honest_tokens,
    record_byok_usage,
)
from app.services.billing.credit_coordinator import byok_no_debit_result
from app.services.llm.base import LLMUsage
from app.services.llm.entitlements import (
    BYOKProviderConfig,
    InferenceEntitlementMode,
    OrganizationEntitlement,
)
from app.services.llm.managed_turn import execute_byok_accounting_bypass


def test_byok_usage_model_constraints_and_defaults() -> None:
    tbl = ByokUsageRecord.__table__
    assert tbl.name == "byok_usage_records"
    names = {c.name for c in tbl.constraints if c.name}
    assert "fk_byok_usage_conversation_identity" in names
    assert "uq_byok_usage_org_req" in names
    assert "ck_byok_usage_provider" in names
    assert "ck_byok_usage_billing_mode" in names
    assert "ck_byok_usage_cost_status" in names
    assert "ck_byok_usage_delivery_mode" in names
    assert "ck_byok_usage_outcome" in names
    assert "ck_byok_usage_non_negative_tokens" in names
    # No credential or prompt/response columns exist
    cols = {c.name for c in tbl.columns}
    for forbidden in ("api_key", "encrypted_api_key", "prompt", "response", "content", "authorization"):
        assert forbidden not in cols


def test_extract_honest_tokens_never_fabricates_zero_for_missing_usage() -> None:
    reported, missing = _extract_honest_tokens(None)
    assert reported is False
    assert all(v is None for v in missing.values())

    usage = LLMUsage(
        prompt_tokens=120,
        completion_tokens=45,
        total_tokens=165,
        cached_prompt_tokens=20,
        thinking_tokens=10,
        cache_creation_5m_prompt_tokens=5,
        cache_creation_1h_prompt_tokens=2,
    )
    reported2, tok = _extract_honest_tokens(usage)
    assert reported2 is True
    assert tok["input_tokens"] == 120
    assert tok["output_tokens"] == 45
    assert tok["cached_input_tokens"] == 20
    assert tok["thinking_tokens"] == 10
    assert tok["cache_creation_5m_tokens"] == 5
    assert tok["cache_creation_1h_tokens"] == 2


def test_byok_bypass_reports_customer_billed_unknown_without_debit() -> None:
    org_id = uuid.uuid4()
    ent = OrganizationEntitlement(
        mode=InferenceEntitlementMode.PAID_BYOK,
        organization_id=org_id,
        permitted_providers=frozenset({"openai", "gemini", "claude"}),
        is_paid=True,
        byok_config=BYOKProviderConfig(provider_name="openai", model_name="gpt-4o", has_valid_key=True),
    )
    res = execute_byok_accounting_bypass(ent)
    assert res == byok_no_debit_result()
    assert res.provider_cost_status == BYOK_PROVIDER_COST_STATUS
    assert res.credits_reserved == 0
    assert res.credits_consumed == 0
    assert BYOK_BILLING_MODE == "byok"


@pytest.mark.asyncio
async def test_record_byok_usage_rejects_invalid_provider_mode_outcome_and_cross_tenant() -> None:
    org_id, bot_id, conv_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    db = MagicMock()

    # Unsupported provider (groq cannot be BYOK)
    with pytest.raises(ByokUsageValidationError):
        await record_byok_usage(
            db, organization_id=org_id, chatbot_id=bot_id, conversation_id=conv_id,
            request_correlation_id="req-1", provider="groq", model_name="llama",
            delivery_mode="non_streaming", outcome="completed",
        )

    # Unsupported delivery_mode
    with pytest.raises(ByokUsageValidationError):
        await record_byok_usage(
            db, organization_id=org_id, chatbot_id=bot_id, conversation_id=conv_id,
            request_correlation_id="req-1", provider="openai", model_name="gpt-4o",
            delivery_mode="batch", outcome="completed",
        )

    # Unsupported outcome
    with pytest.raises(ByokUsageValidationError):
        await record_byok_usage(
            db, organization_id=org_id, chatbot_id=bot_id, conversation_id=conv_id,
            request_correlation_id="req-1", provider="claude", model_name="claude-3-5-sonnet",
            delivery_mode="streaming", outcome="made_up",
        )

    # Cross-tenant / invalid conversation ownership
    not_found = MagicMock()
    not_found.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=not_found)
    with pytest.raises(ByokUsageTenantError):
        await record_byok_usage(
            db, organization_id=org_id, chatbot_id=bot_id, conversation_id=conv_id,
            request_correlation_id="req-1", provider="gemini", model_name="gemini-2.5-flash",
            delivery_mode="non_streaming", outcome="completed",
        )
