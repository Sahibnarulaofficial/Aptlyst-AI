"""Offline integration tests for Stage F.4.5.1 non-streaming runtime integration."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest

from app.services.billing.credit_conversion import CreditRateSchedule
from app.services.billing.credit_coordinator import (
    BYOK_PRICING_VERSION,
    BYOK_PROVIDER_COST_STATUS,
    CoordinatorOutcomeStatus,
    CreditCoordinator,
)
from app.services.billing.credit_ledger.contract import (
    CreditAccountRecord,
    VerifiedTenantContext,
)
from app.services.llm.base import (
    LLMConfigurationError,
    LLMMessage,
    LLMProviderError,
    LLMResponse,
    LLMTimeoutError,
    LLMUsage,
)
from app.services.llm.entitlements import (
    InferenceEntitlementMode,
    ManagedGeminiConfig,
    OrganizationEntitlement,
)
from app.services.llm.managed_turn import (
    ManagedTurnStatus,
    execute_byok_accounting_bypass,
    execute_non_streaming_managed_gemini_turn,
)


def _schedule() -> CreditRateSchedule:
    return CreditRateSchedule(
        model_name="gemini-test-model",
        pricing_version="test-pricing-v1",
        conversion_version="test-conv-v1",
        input_rate_micros_per_million=1_500_000,
        cached_input_rate_micros_per_million=75_000,
        output_rate_micros_per_million=7_500_000,
        thinking_billed_as_output=True,
        is_active=True,
    )


def _acct(org_id: uuid.UUID, period_id: uuid.UUID, pool: str, granted: int) -> CreditAccountRecord:
    ts = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)
    return CreditAccountRecord(
        id=uuid.uuid4(),
        organization_id=org_id,
        billing_period_id=period_id,
        pool_type=pool,
        status="active",
        granted_credits=granted,
        consumed_credits=0,
        reserved_credits=0,
        expired_credits=0,
        absorbed_overrun_credits=0,
        created_at=ts,
        updated_at=ts,
    )


def _coord(accounts: list[CreditAccountRecord]) -> tuple[CreditCoordinator, MagicMock]:
    client = MagicMock()
    client.list_credit_accounts = AsyncMock(return_value=accounts)
    client.reserve_credits = AsyncMock(return_value=MagicMock())
    client.consume_credits = AsyncMock(return_value=MagicMock())
    client.release_credits = AsyncMock(return_value=MagicMock())
    client.record_overrun = AsyncMock(return_value=MagicMock())
    return CreditCoordinator(client=client), client


def _managed_ent(org_id: uuid.UUID) -> OrganizationEntitlement:
    return OrganizationEntitlement(
        mode=InferenceEntitlementMode.PAID_MANAGED_GEMINI,
        organization_id=org_id,
        permitted_providers=frozenset({"gemini"}),
        is_paid=True,
        managed_gemini_config=ManagedGeminiConfig(model_name="gemini-test-model"),
    )


def _provider(name: str = "gemini", *, response: LLMResponse | None = None, exc: Exception | None = None) -> MagicMock:
    p = MagicMock()
    p.provider_name = name
    if exc is not None:
        p.generate_reply = AsyncMock(side_effect=exc)
    else:
        p.generate_reply = AsyncMock(return_value=response)
    return p


def _clear_dispute_db() -> AsyncMock:
    db = AsyncMock()
    res = MagicMock()
    res.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=res)
    return db


@pytest.mark.asyncio
async def test_managed_gemini_turn_reserves_infers_and_settles_actual_usage() -> None:
    org_id, period_id, task_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    tenant = VerifiedTenantContext(organization_id=org_id, source="chatbot_owner_verified")
    coord, client = _coord([_acct(org_id, period_id, "included", 1_000_000)])
    resp = LLMResponse(
        content="Hello visitor",
        model="gemini-test-model",
        usage=LLMUsage(prompt_tokens=500, completion_tokens=0, total_tokens=500),
    )

    out = await execute_non_streaming_managed_gemini_turn(
        entitlement=_managed_ent(org_id),
        provider=_provider("gemini", response=resp),
        coordinator=coord,
        tenant=tenant,
        billing_period_id=period_id,
        generation_task_id=task_id,
        attempt_number=1,
        schedule=_schedule(),
        reservation_micro_credits=200_000,
        messages=[LLMMessage(role="user", content="Hi")],
        db=_clear_dispute_db(),
    )
    assert out.status == ManagedTurnStatus.COMPLETED
    assert out.response is resp
    assert out.settlement is not None
    assert out.settlement.consumed_micro_credits == 62_500
    assert out.settlement.released_micro_credits == 137_500
    assert client.reserve_credits.await_count == 1
    assert client.consume_credits.await_count == 1
    assert client.release_credits.await_count == 1


@pytest.mark.asyncio
async def test_managed_gemini_definite_timeout_cancel_and_tenant_mismatch() -> None:
    org_id, other_org, period_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    tenant = VerifiedTenantContext(organization_id=org_id, source="chatbot_owner_verified")
    coord, client = _coord([_acct(org_id, period_id, "included", 1_000_000)])

    # 1. Definite rejection releases reservation
    out_def = await execute_non_streaming_managed_gemini_turn(
        entitlement=_managed_ent(org_id),
        provider=_provider("gemini", exc=LLMProviderError("bad req", status_code=400, is_definite_rejection=True)),
        coordinator=coord,
        tenant=tenant,
        billing_period_id=period_id,
        generation_task_id=uuid.uuid4(),
        attempt_number=1,
        schedule=_schedule(),
        reservation_micro_credits=50_000,
        messages=[LLMMessage(role="user", content="Hi")],
        db=_clear_dispute_db(),
    )
    assert out_def.status == ManagedTurnStatus.DEFINITE_PRE_DISPATCH_FAILURE
    assert client.release_credits.await_count == 1

    # 2. Timeout retains reservation (NO release)
    c2, cl2 = _coord([_acct(org_id, period_id, "included", 1_000_000)])
    out_to = await execute_non_streaming_managed_gemini_turn(
        entitlement=_managed_ent(org_id),
        provider=_provider("gemini", exc=LLMTimeoutError("timeout")),
        coordinator=c2,
        tenant=tenant,
        billing_period_id=period_id,
        generation_task_id=uuid.uuid4(),
        attempt_number=1,
        schedule=_schedule(),
        reservation_micro_credits=50_000,
        messages=[LLMMessage(role="user", content="Hi")],
        db=_clear_dispute_db(),
    )
    assert out_to.status == ManagedTurnStatus.RECONCILIATION_REQUIRED
    assert out_to.reconciliation is not None and out_to.reconciliation.retained_micro_credits == 50_000
    assert cl2.release_credits.await_count == 0

    # 3. CancelledError propagates and does NOT release reservation
    c3, cl3 = _coord([_acct(org_id, period_id, "included", 1_000_000)])
    with pytest.raises(asyncio.CancelledError):
        await execute_non_streaming_managed_gemini_turn(
            entitlement=_managed_ent(org_id),
            provider=_provider("gemini", exc=asyncio.CancelledError()),
            coordinator=c3,
            tenant=tenant,
            billing_period_id=period_id,
            generation_task_id=uuid.uuid4(),
            attempt_number=1,
            schedule=_schedule(),
            reservation_micro_credits=50_000,
            messages=[LLMMessage(role="user", content="Hi")],
            db=_clear_dispute_db(),
        )
    assert cl3.release_credits.await_count == 0

    # 4. Tenant mismatch blocks before touching ledger
    c4, cl4 = _coord([_acct(org_id, period_id, "included", 1_000_000)])
    out_mm = await execute_non_streaming_managed_gemini_turn(
        entitlement=_managed_ent(org_id),
        provider=_provider("gemini"),
        coordinator=c4,
        tenant=VerifiedTenantContext(organization_id=other_org, source="chatbot_owner_verified"),
        billing_period_id=period_id,
        generation_task_id=uuid.uuid4(),
        attempt_number=1,
        schedule=_schedule(),
        reservation_micro_credits=50_000,
        messages=[LLMMessage(role="user", content="Hi")],
        db=_clear_dispute_db(),
    )
    assert out_mm.status == ManagedTurnStatus.BLOCKED
    assert cl4.reserve_credits.await_count == 0

    # 5. Wrong provider (e.g. groq) blocked before touching ledger
    out_wp = await execute_non_streaming_managed_gemini_turn(
        entitlement=_managed_ent(org_id),
        provider=_provider("groq"),
        coordinator=c4,
        tenant=tenant,
        billing_period_id=period_id,
        generation_task_id=uuid.uuid4(),
        attempt_number=1,
        schedule=_schedule(),
        reservation_micro_credits=50_000,
        messages=[LLMMessage(role="user", content="Hi")],
        db=_clear_dispute_db(),
    )
    assert out_wp.status == ManagedTurnStatus.BLOCKED
    assert cl4.reserve_credits.await_count == 0


def test_byok_bypass_zero_debit_and_rejects_wrong_mode() -> None:
    org_id = uuid.uuid4()
    byok_ent = OrganizationEntitlement(
        mode=InferenceEntitlementMode.PAID_BYOK,
        organization_id=org_id,
        permitted_providers=frozenset({"openai", "gemini", "claude"}),
        is_paid=True,
    )
    res = execute_byok_accounting_bypass(byok_ent)
    assert res.status == CoordinatorOutcomeStatus.BYOK_NO_DEBIT
    assert res.provider_cost_status == BYOK_PROVIDER_COST_STATUS
    assert res.pricing_version == BYOK_PRICING_VERSION
    assert res.credits_reserved == 0
    assert res.credits_consumed == 0

    with pytest.raises(LLMConfigurationError):
        execute_byok_accounting_bypass(_managed_ent(org_id))
