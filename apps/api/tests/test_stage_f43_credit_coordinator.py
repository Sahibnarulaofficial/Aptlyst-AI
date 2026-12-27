"""Offline tests for Stage F.4.3 Credit Reservation & Settlement Coordinator."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest

from app.services.billing.credit_conversion import (
    CANDIDATE_GEMINI_HELIUM_SCHEDULE,
    CreditRateSchedule,
)
from app.services.billing.credit_coordinator import (
    BYOK_PRICING_VERSION,
    BYOK_PROVIDER_COST_STATUS,
    CoordinatorOutcomeStatus,
    CreditCompensationUncertainError,
    CreditCoordinator,
    CreditCoordinatorError,
    CreditReconciliationResult,
    CreditSettlementResult,
    InsufficientCreditsError,
    build_credit_idempotency_key,
    byok_no_debit_result,
    plan_pool_allocations,
    select_eligible_accounts,
)
from app.services.billing.credit_ledger.contract import (
    CreditAccountRecord,
    VerifiedTenantContext,
)
from app.services.llm.base import LLMUsage


def _active_test_schedule() -> CreditRateSchedule:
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


def _acct(
    org_id: uuid.UUID,
    period_id: uuid.UUID,
    pool: str,
    *,
    granted: int,
    consumed: int = 0,
    status: str = "active",
    age_s: int = 0,
) -> CreditAccountRecord:
    ts = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc) + timedelta(seconds=age_s)
    return CreditAccountRecord(
        id=uuid.uuid4(),
        organization_id=org_id,
        billing_period_id=period_id,
        pool_type=pool,
        status=status,  # type: ignore[arg-type]
        granted_credits=granted,
        consumed_credits=consumed,
        reserved_credits=0,
        expired_credits=0,
        absorbed_overrun_credits=0,
        created_at=ts,
        updated_at=ts,
    )


def _fake_client(accounts: list[CreditAccountRecord]) -> MagicMock:
    client = MagicMock()
    client.list_credit_accounts = AsyncMock(return_value=accounts)
    client.reserve_credits = AsyncMock(return_value=MagicMock())
    client.consume_credits = AsyncMock(return_value=MagicMock())
    client.release_credits = AsyncMock(return_value=MagicMock())
    client.record_overrun = AsyncMock(return_value=MagicMock())
    return client


def test_account_selection_priority_fifo_and_filters() -> None:
    org_id = uuid.uuid4()
    other_org = uuid.uuid4()
    period_id = uuid.uuid4()
    other_period = uuid.uuid4()

    pur_new = _acct(org_id, period_id, "purchased", granted=500, age_s=10)
    pur_old = _acct(org_id, period_id, "purchased", granted=500, age_s=0)
    inc = _acct(org_id, period_id, "included", granted=300, age_s=20)
    closing = _acct(org_id, period_id, "included", granted=999, status="closing")
    wrong_org = _acct(other_org, period_id, "included", granted=999)
    wrong_bp = _acct(org_id, other_period, "included", granted=999)

    ordered = select_eligible_accounts(
        [pur_new, wrong_org, closing, wrong_bp, inc, pur_old],
        organization_id=org_id,
        billing_period_id=period_id,
    )
    assert [a.id for a in ordered] == [inc.id, pur_old.id, pur_new.id]

    plan = plan_pool_allocations(ordered, required_micro_credits=600)
    assert [(a.pool_type, amt) for a, amt in plan] == [
        ("included", 300),
        ("purchased", 300),
    ]

    with pytest.raises(InsufficientCreditsError):
        plan_pool_allocations(ordered, required_micro_credits=5_000)


def test_idempotency_keys_deterministic_and_attempt_scoped() -> None:
    task_id = uuid.uuid4()
    k1 = build_credit_idempotency_key(
        action="reserve", generation_task_id=task_id, attempt_number=1, pool_type="included"
    )
    k2 = build_credit_idempotency_key(
        action="reserve", generation_task_id=task_id, attempt_number=1, pool_type="included"
    )
    k3 = build_credit_idempotency_key(
        action="reserve", generation_task_id=task_id, attempt_number=2, pool_type="included"
    )
    assert k1 == k2
    assert k1 != k3
    assert len(k1) <= 128

    with pytest.raises(CreditCoordinatorError):
        build_credit_idempotency_key(
            action="bad", generation_task_id=task_id, attempt_number=1, pool_type="included"
        )
    with pytest.raises(CreditCoordinatorError):
        build_credit_idempotency_key(
            action="reserve", generation_task_id=task_id, attempt_number=0, pool_type="included"
        )


def _clear_dispute_db() -> AsyncMock:
    db = AsyncMock()
    res = MagicMock()
    res.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=res)
    return db


@pytest.mark.asyncio
async def test_reserve_rejects_inactive_schedule_and_non_gemini() -> None:
    tenant = VerifiedTenantContext(organization_id=uuid.uuid4(), source="chatbot_owner_verified")
    coord = CreditCoordinator(client=_fake_client([]))

    with pytest.raises(CreditCoordinatorError, match="inactive"):
        await coord.reserve_for_turn(
            tenant=tenant,
            billing_period_id=uuid.uuid4(),
            generation_task_id=uuid.uuid4(),
            attempt_number=1,
            provider="gemini",
            model_name="gemini-helium",
            schedule=CANDIDATE_GEMINI_HELIUM_SCHEDULE,
            reservation_micro_credits=1_000,
            db=_clear_dispute_db(),
        )

    with pytest.raises(CreditCoordinatorError, match="restricted to 'gemini'"):
        await coord.reserve_for_turn(
            tenant=tenant,
            billing_period_id=uuid.uuid4(),
            generation_task_id=uuid.uuid4(),
            attempt_number=1,
            provider="groq",
            model_name="gemini-test-model",
            schedule=_active_test_schedule(),
            reservation_micro_credits=1_000,
            db=_clear_dispute_db(),
        )


@pytest.mark.asyncio
async def test_reserve_settle_release_overrun_and_uncertain_lifecycle() -> None:
    org_id = uuid.uuid4()
    period_id = uuid.uuid4()
    task_id = uuid.uuid4()
    tenant = VerifiedTenantContext(organization_id=org_id, source="chatbot_owner_verified")
    schedule = _active_test_schedule()
    inc = _acct(org_id, period_id, "included", granted=1_000_000)
    pur = _acct(org_id, period_id, "purchased", granted=1_000_000)
    client = _fake_client([inc, pur])
    coord = CreditCoordinator(client=client)

    # 1. Multi-pool reservation (1.2M micro-credits -> 1M included + 200k purchased)
    handle = await coord.reserve_for_turn(
        tenant=tenant,
        billing_period_id=period_id,
        generation_task_id=task_id,
        attempt_number=1,
        provider="gemini",
        model_name="gemini-test-model",
        schedule=schedule,
        reservation_micro_credits=1_200_000,
        db=_clear_dispute_db(),
    )
    assert handle.status == CoordinatorOutcomeStatus.RESERVED
    assert [(a.pool_type, a.reserved_micro_credits) for a in handle.allocations] == [
        ("included", 1_000_000),
        ("purchased", 200_000),
    ]
    assert client.reserve_credits.await_count == 2

    # 2. Settlement under reservation -> consume actual + release leftover
    # 500 input tokens = 750 micros -> 750 * 1e9 / 12e6 = 62,500 micro-credits
    settled = await coord.settle_turn(
        reservation=handle,
        schedule=schedule,
        usage=LLMUsage(prompt_tokens=500, total_tokens=500),
    )
    assert isinstance(settled, CreditSettlementResult)
    assert settled.status == CoordinatorOutcomeStatus.SETTLED
    assert settled.actual_micro_credits == 62_500
    assert settled.consumed_micro_credits == 62_500
    assert settled.released_micro_credits == 1_137_500
    assert settled.overrun_micro_credits == 0
    assert client.record_overrun.await_count == 0

    # 3. Overrun settlement (usage exceeds reservation -> absorbed overrun, no debt)
    client2 = _fake_client([_acct(org_id, period_id, "included", granted=100_000)])
    coord2 = CreditCoordinator(client=client2)
    h2 = await coord2.reserve_for_turn(
        tenant=tenant,
        billing_period_id=period_id,
        generation_task_id=uuid.uuid4(),
        attempt_number=1,
        provider="gemini",
        model_name="gemini-test-model",
        schedule=schedule,
        reservation_micro_credits=10_000,
        db=_clear_dispute_db(),
    )
    over = await coord2.settle_turn(
        reservation=h2,
        schedule=schedule,
        usage=LLMUsage(prompt_tokens=500, total_tokens=500),  # 62,500 > 10,000
    )
    assert isinstance(over, CreditSettlementResult)
    assert over.status == CoordinatorOutcomeStatus.SETTLED_WITH_OVERRUN
    assert over.consumed_micro_credits == 10_000
    assert over.overrun_micro_credits == 52_500
    assert client2.record_overrun.await_count == 1

    # 4. Missing usage quarantines without releasing reservation
    client3 = _fake_client([inc])
    coord3 = CreditCoordinator(client=client3)
    h3 = await coord3.reserve_for_turn(
        tenant=tenant,
        billing_period_id=period_id,
        generation_task_id=uuid.uuid4(),
        attempt_number=1,
        provider="gemini",
        model_name="gemini-test-model",
        schedule=schedule,
        reservation_micro_credits=50_000,
        db=_clear_dispute_db(),
    )
    quar = await coord3.settle_turn(reservation=h3, schedule=schedule, usage=None)
    assert isinstance(quar, CreditReconciliationResult)
    assert quar.status == CoordinatorOutcomeStatus.RECONCILIATION_REQUIRED
    assert quar.reconciliation_required is True
    assert quar.retained_micro_credits == 50_000
    assert client3.release_credits.await_count == 0
    assert client3.consume_credits.await_count == 0

    # 5. Definite pre-processing failure releases reservation cleanly
    rel = await coord3.release_on_definite_failure(reservation=h3)
    assert rel.status == CoordinatorOutcomeStatus.RELEASED
    assert rel.released_micro_credits == 50_000
    assert client3.release_credits.await_count == 1


def test_byok_no_debit_result_contract() -> None:
    res = byok_no_debit_result()
    assert res.status == CoordinatorOutcomeStatus.BYOK_NO_DEBIT
    assert res.provider_cost_status == BYOK_PROVIDER_COST_STATUS
    assert res.pricing_version == BYOK_PRICING_VERSION
    assert res.credits_reserved == 0
    assert res.credits_consumed == 0


@pytest.mark.asyncio
async def test_f431_multi_pool_compensation_and_partial_failure_safety() -> None:
    org_id = uuid.uuid4()
    period_id = uuid.uuid4()
    task_id = uuid.uuid4()
    tenant = VerifiedTenantContext(organization_id=org_id, source="chatbot_owner_verified")
    schedule = _active_test_schedule()
    inc = _acct(org_id, period_id, "included", granted=1_000_000)
    pur = _acct(org_id, period_id, "purchased", granted=1_000_000)

    # 1. Second reservation fails; compensation release of first SUCCEEDS -> original error raised
    c1 = _fake_client([inc, pur])
    c1.reserve_credits = AsyncMock(side_effect=[MagicMock(), RuntimeError("db down")])
    with pytest.raises(RuntimeError, match="db down"):
        await CreditCoordinator(client=c1).reserve_for_turn(
            tenant=tenant,
            billing_period_id=period_id,
            generation_task_id=task_id,
            attempt_number=1,
            provider="gemini",
            model_name="gemini-test-model",
            schedule=schedule,
            reservation_micro_credits=1_200_000,
            db=_clear_dispute_db(),
        )
    assert c1.release_credits.await_count == 1

    # 2. Second reservation fails AND compensation release fails -> CreditCompensationUncertainError
    c2 = _fake_client([inc, pur])
    c2.reserve_credits = AsyncMock(side_effect=[MagicMock(), RuntimeError("db down")])
    c2.release_credits = AsyncMock(side_effect=RuntimeError("release lost"))
    with pytest.raises(CreditCompensationUncertainError) as exc:
        await CreditCoordinator(client=c2).reserve_for_turn(
            tenant=tenant,
            billing_period_id=period_id,
            generation_task_id=task_id,
            attempt_number=2,
            provider="gemini",
            model_name="gemini-test-model",
            schedule=schedule,
            reservation_micro_credits=1_200_000,
            db=_clear_dispute_db(),
        )
    assert exc.value.reconciliation.reconciliation_required is True
    assert exc.value.reconciliation.retained_micro_credits == 1_000_000
    assert len(exc.value.reconciliation.allocations) == 1
    assert exc.value.reconciliation.allocations[0].pool_type == "included"

    # 3. Partial settlement failure returns CreditReconciliationResult (never silent success)
    c3 = _fake_client([inc, pur])
    coord3 = CreditCoordinator(client=c3)
    h3 = await coord3.reserve_for_turn(
        tenant=tenant,
        billing_period_id=period_id,
        generation_task_id=uuid.uuid4(),
        attempt_number=1,
        provider="gemini",
        model_name="gemini-test-model",
        schedule=schedule,
        reservation_micro_credits=1_200_000,
        db=_clear_dispute_db(),
    )
    c3.consume_credits = AsyncMock(side_effect=[MagicMock(), RuntimeError("consume lost")])
    res_settle = await coord3.settle_turn(
        reservation=h3,
        schedule=schedule,
        usage=LLMUsage(prompt_tokens=10_000, total_tokens=10_000),  # 1,250,000 > 1,000,000
    )
    assert isinstance(res_settle, CreditReconciliationResult)
    assert res_settle.reconciliation_required is True
    assert res_settle.retained_micro_credits == 200_000
    assert len(res_settle.completed_actions) == 1

    # 4. Partial release failure returns CreditReconciliationResult (never falsely reports RELEASED)
    c4 = _fake_client([inc, pur])
    coord4 = CreditCoordinator(client=c4)
    h4 = await coord4.reserve_for_turn(
        tenant=tenant,
        billing_period_id=period_id,
        generation_task_id=uuid.uuid4(),
        attempt_number=1,
        provider="gemini",
        model_name="gemini-test-model",
        schedule=schedule,
        reservation_micro_credits=1_200_000,
        db=_clear_dispute_db(),
    )
    c4.release_credits = AsyncMock(side_effect=[MagicMock(), RuntimeError("release timeout")])
    res_rel = await coord4.release_on_definite_failure(reservation=h4)
    assert isinstance(res_rel, CreditReconciliationResult)
    assert res_rel.reconciliation_required is True
    assert res_rel.retained_micro_credits == 200_000
    assert len(res_rel.allocations) == 1
    assert res_rel.allocations[0].pool_type == "purchased"
    assert len(res_rel.completed_actions) == 1

    # 5. Version mismatch between reservation and settlement fails closed
    wrong_ver = CreditRateSchedule(
        model_name="gemini-test-model",
        pricing_version="test-pricing-v2",
        conversion_version="test-conv-v1",
        input_rate_micros_per_million=1_500_000,
        cached_input_rate_micros_per_million=75_000,
        output_rate_micros_per_million=7_500_000,
        is_active=True,
    )
    with pytest.raises(CreditCoordinatorError, match="does not match"):
        await coord4.settle_turn(
            reservation=h4,
            schedule=wrong_ver,
            usage=LLMUsage(prompt_tokens=100, total_tokens=100),
        )
