"""Unit tests for Stage 3B.3-D-E.1 Anthropic cache-creation accounting foundation.

Uses test-local synthetic pricing only; no Anthropic catalog rates are introduced here.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import uuid

from pydantic import ValidationError
import pytest

from app.models.billing import LLMUsageLog, OrganizationBillingPeriod, ReservationStatus, UsageReservation
from app.services.billing.accounting import AccountingErrorCode, settle_reservation
from app.services.billing.pricing import (
    InvalidPricingRateError,
    InvalidTokenCountError,
    ModelPricing,
    TurnCostEstimate,
    calculate_max_turn_cost,
    calculate_turn_cost,
)
from app.services.llm.base import LLMUsage

API_DIR = Path(__file__).resolve().parent.parent


def _test_pricing(
    *,
    c5m_rate: int | None = 1_250_000,
    c1h_rate: int | None = 2_000_000,
    cached_rate: int | None = 100_000,
) -> ModelPricing:
    return ModelPricing(
        model_name="test-cache-ttl-model",
        pricing_version="test-cache-ttl-v1",
        input_rate_micros_per_million=1_000_000,
        output_rate_micros_per_million=5_000_000,
        max_input_tokens=100_000,
        max_output_tokens=10_000,
        cached_input_rate_micros_per_million=cached_rate,
        cache_creation_5m_rate_micros_per_million=c5m_rate,
        cache_creation_1h_rate_micros_per_million=c1h_rate,
    )


class _ScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _FakeSettlementSession:
    """Minimal AsyncSession double for deterministic settle_reservation unit tests."""

    def __init__(self, responses: list):
        self._responses = list(responses)
        self.added: list = []
        self.flushed: bool = False

    async def execute(self, stmt):
        if not self._responses:
            raise AssertionError(f"Unexpected execute call: {stmt}")
        return _ScalarResult(self._responses.pop(0))

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        self.flushed = True


# =============================================================================
# 1. LLMUsage validation
# =============================================================================


def test_llm_usage_defaults_backward_compatible() -> None:
    usage = LLMUsage(prompt_tokens=100, completion_tokens=20, total_tokens=120)
    assert usage.cached_prompt_tokens == 0
    assert usage.cache_creation_5m_prompt_tokens == 0
    assert usage.cache_creation_1h_prompt_tokens == 0


def test_llm_usage_valid_ttl_breakdown() -> None:
    usage = LLMUsage(
        prompt_tokens=1000,
        completion_tokens=50,
        total_tokens=1050,
        cached_prompt_tokens=400,
        cache_creation_5m_prompt_tokens=300,
        cache_creation_1h_prompt_tokens=300,
    )
    assert (
        usage.prompt_tokens
        - usage.cached_prompt_tokens
        - usage.cache_creation_5m_prompt_tokens
        - usage.cache_creation_1h_prompt_tokens
        == 0
    )


@pytest.mark.parametrize(
    "field,bad_value",
    [
        ("prompt_tokens", True),
        ("prompt_tokens", -1),
        ("prompt_tokens", "10"),
        ("cached_prompt_tokens", False),
        ("cached_prompt_tokens", -5),
        ("cache_creation_5m_prompt_tokens", True),
        ("cache_creation_5m_prompt_tokens", -1),
        ("cache_creation_5m_prompt_tokens", 1.5),
        ("cache_creation_5m_prompt_tokens", "5"),
        ("cache_creation_1h_prompt_tokens", False),
        ("cache_creation_1h_prompt_tokens", -2),
        ("cache_creation_1h_prompt_tokens", "2"),
    ],
)
def test_llm_usage_rejects_booleans_negatives_and_malformed(field: str, bad_value) -> None:
    kwargs = {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}
    kwargs[field] = bad_value
    with pytest.raises(ValidationError):
        LLMUsage(**kwargs)


def test_llm_usage_rejects_combined_cache_sum_exceeding_prompt() -> None:
    with pytest.raises(ValidationError, match="Combined cache tokens"):
        LLMUsage(
            prompt_tokens=100,
            completion_tokens=10,
            total_tokens=110,
            cached_prompt_tokens=40,
            cache_creation_5m_prompt_tokens=40,
            cache_creation_1h_prompt_tokens=21,
        )


# =============================================================================
# 2. Pricing & TurnCostEstimate
# =============================================================================


def test_model_pricing_rejects_invalid_ttl_rates() -> None:
    with pytest.raises(InvalidPricingRateError):
        _test_pricing(c5m_rate=-1)
    with pytest.raises(InvalidPricingRateError):
        _test_pricing(c1h_rate=True)  # type: ignore[arg-type]


def test_calculate_turn_cost_prices_all_categories_separately() -> None:
    pricing = _test_pricing()
    # prompt=1000: read=200, 5m=300, 1h=100 -> uncached=400
    # uncached: 400 * 1_000_000 / 1_000_000 = 400
    # read:     200 *   100_000 / 1_000_000 =  20
    # 5m:       300 * 1_250_000 / 1_000_000 = 375
    # 1h:       100 * 2_000_000 / 1_000_000 = 200
    # input_cost = 995
    # output:   50 * 5_000_000 / 1_000_000 = 250
    # total_cost = 1245
    est = calculate_turn_cost(
        pricing=pricing,
        prompt_tokens=1000,
        completion_tokens=50,
        cached_prompt_tokens=200,
        cache_creation_5m_prompt_tokens=300,
        cache_creation_1h_prompt_tokens=100,
    )
    assert est.input_cost_micros == 995
    assert est.output_cost_micros == 250
    assert est.total_cost_micros == 1245
    assert est.cached_prompt_tokens == 200
    assert est.cache_creation_5m_prompt_tokens == 300
    assert est.cache_creation_1h_prompt_tokens == 100
    assert est.total_tokens == 1050


def test_calculate_turn_cost_zero_ttl_with_none_rates_succeeds() -> None:
    pricing = _test_pricing(c5m_rate=None, c1h_rate=None)
    est = calculate_turn_cost(
        pricing=pricing,
        prompt_tokens=100,
        completion_tokens=20,
        cached_prompt_tokens=50,
    )
    assert est.input_cost_micros == 50 + 5
    assert est.output_cost_micros == 100
    assert est.cache_creation_5m_prompt_tokens == 0
    assert est.cache_creation_1h_prompt_tokens == 0


def test_calculate_turn_cost_fails_closed_when_5m_rate_missing() -> None:
    pricing = _test_pricing(c5m_rate=None)
    with pytest.raises(InvalidPricingRateError, match="cache_creation_5m_rate_micros_per_million"):
        calculate_turn_cost(
            pricing=pricing,
            prompt_tokens=100,
            completion_tokens=10,
            cache_creation_5m_prompt_tokens=1,
        )


def test_calculate_turn_cost_fails_closed_when_1h_rate_missing() -> None:
    pricing = _test_pricing(c1h_rate=None)
    with pytest.raises(InvalidPricingRateError, match="cache_creation_1h_rate_micros_per_million"):
        calculate_turn_cost(
            pricing=pricing,
            prompt_tokens=100,
            completion_tokens=10,
            cache_creation_1h_prompt_tokens=1,
        )


def test_calculate_turn_cost_rejects_combined_cache_overflow() -> None:
    pricing = _test_pricing()
    with pytest.raises(InvalidTokenCountError, match="Combined cache tokens"):
        calculate_turn_cost(
            pricing=pricing,
            prompt_tokens=100,
            completion_tokens=10,
            cached_prompt_tokens=50,
            cache_creation_5m_prompt_tokens=30,
            cache_creation_1h_prompt_tokens=21,
        )


def test_turn_cost_estimate_rejects_combined_cache_overflow() -> None:
    with pytest.raises(ValueError, match="Combined cache tokens"):
        TurnCostEstimate(
            pricing_version="v1",
            model_name="m",
            prompt_tokens=100,
            completion_tokens=10,
            total_tokens=110,
            input_cost_micros=100,
            output_cost_micros=10,
            total_cost_micros=110,
            cached_prompt_tokens=40,
            cache_creation_5m_prompt_tokens=40,
            cache_creation_1h_prompt_tokens=21,
        )


def test_calculate_max_turn_cost_remains_conservative() -> None:
    pricing = _test_pricing()
    est = calculate_max_turn_cost(pricing, custom_max_input_tokens=1000, custom_max_output_tokens=100)
    assert est.cached_prompt_tokens == 0
    assert est.cache_creation_5m_prompt_tokens == 0
    assert est.cache_creation_1h_prompt_tokens == 0
    assert est.input_cost_micros == 1000
    assert est.output_cost_micros == 500


# =============================================================================
# 3. settle_reservation validation, persistence & replay
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"cache_creation_5m_prompt_tokens": 10},
        {"cache_creation_1h_prompt_tokens": 10},
        {"prompt_tokens": 100, "cache_creation_5m_prompt_tokens": -1},
        {"prompt_tokens": 100, "cache_creation_1h_prompt_tokens": True},
        {
            "prompt_tokens": 100,
            "cached_prompt_tokens": 50,
            "cache_creation_5m_prompt_tokens": 30,
            "cache_creation_1h_prompt_tokens": 21,
        },
    ],
)
async def test_settle_reservation_rejects_invalid_ttl_inputs(kwargs: dict) -> None:
    session = _FakeSettlementSession([])
    result = await settle_reservation(
        session,  # type: ignore[arg-type]
        reservation_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        actual_tokens=120,
        actual_cost_micros=500,
        **kwargs,
    )
    assert result.success is False
    assert result.error_code == AccountingErrorCode.INVALID_INPUT


@pytest.mark.asyncio
async def test_settle_reservation_persists_ttl_fields_and_replays_cleanly() -> None:
    org_id = uuid.uuid4()
    bp_id = uuid.uuid4()
    res_id = uuid.uuid4()
    task_id = uuid.uuid4()
    now = datetime.now(timezone.utc)

    period = OrganizationBillingPeriod(
        id=bp_id,
        organization_id=org_id,
        plan_tier="free",
        period_start=now - timedelta(days=1),
        period_end=now + timedelta(days=29),
        monthly_token_quota=100_000,
        tokens_used=0,
        tokens_reserved=2000,
        cost_micros_used=0,
        cost_micros_reserved=10_000,
        is_active=True,
        is_blocked=False,
    )
    reservation = UsageReservation(
        id=res_id,
        generation_task_id=task_id,
        organization_id=org_id,
        billing_period_id=bp_id,
        lease_token="lease-1",
        tokens_reserved=2000,
        cost_micros_reserved=10_000,
        status=ReservationStatus.active,
    )
    task = SimpleNamespace(
        id=task_id,
        organization_id=org_id,
        conversation_id=None,
        visitor_message_id=None,
    )

    session = _FakeSettlementSession([bp_id, period, reservation, task, None])
    res = await settle_reservation(
        session,  # type: ignore[arg-type]
        reservation_id=res_id,
        organization_id=org_id,
        actual_tokens=1050,
        actual_cost_micros=1245,
        prompt_tokens=1000,
        cached_prompt_tokens=200,
        cache_creation_5m_prompt_tokens=300,
        cache_creation_1h_prompt_tokens=100,
        completion_tokens=50,
        provider="test-provider",
        model="test-cache-ttl-model",
        pricing_version="test-cache-ttl-v1",
    )
    assert res.success is True
    assert res.usage_log is not None
    assert res.usage_log.cached_prompt_tokens == 200
    assert res.usage_log.cache_creation_5m_prompt_tokens == 300
    assert res.usage_log.cache_creation_1h_prompt_tokens == 100
    assert session.flushed is True

    # Idempotent replay with exact matching TTL breakdown succeeds
    replay_session = _FakeSettlementSession([bp_id, period, reservation, task, res.usage_log])
    replay_ok = await settle_reservation(
        replay_session,  # type: ignore[arg-type]
        reservation_id=res_id,
        organization_id=org_id,
        actual_tokens=1050,
        actual_cost_micros=1245,
        prompt_tokens=1000,
        cached_prompt_tokens=200,
        cache_creation_5m_prompt_tokens=300,
        cache_creation_1h_prompt_tokens=100,
        completion_tokens=50,
    )
    assert replay_ok.success is True
    assert replay_ok.is_idempotent_replay is True

    # Replay with conflicting 5m count fails closed
    conflict_5m_session = _FakeSettlementSession([bp_id, period, reservation, task, res.usage_log])
    conflict_5m = await settle_reservation(
        conflict_5m_session,  # type: ignore[arg-type]
        reservation_id=res_id,
        organization_id=org_id,
        actual_tokens=1050,
        actual_cost_micros=1245,
        prompt_tokens=1000,
        cached_prompt_tokens=200,
        cache_creation_5m_prompt_tokens=299,
        cache_creation_1h_prompt_tokens=100,
        completion_tokens=50,
    )
    assert conflict_5m.success is False
    assert conflict_5m.error_code == AccountingErrorCode.CONFLICTING_SETTLEMENT

    # Replay with conflicting 1h count fails closed
    conflict_1h_session = _FakeSettlementSession([bp_id, period, reservation, task, res.usage_log])
    conflict_1h = await settle_reservation(
        conflict_1h_session,  # type: ignore[arg-type]
        reservation_id=res_id,
        organization_id=org_id,
        actual_tokens=1050,
        actual_cost_micros=1245,
        prompt_tokens=1000,
        cached_prompt_tokens=200,
        cache_creation_5m_prompt_tokens=300,
        cache_creation_1h_prompt_tokens=101,
        completion_tokens=50,
    )
    assert conflict_1h.success is False
    assert conflict_1h.error_code == AccountingErrorCode.CONFLICTING_SETTLEMENT


# =============================================================================
# 4. Offline Alembic DDL generation
# =============================================================================


def test_offline_upgrade_and_downgrade_ddl_stage3b3de1() -> None:
    up = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "c6d7e8f9a0b5:d7e8f9a0b1c6", "--sql"],
        cwd=str(API_DIR),
        capture_output=True,
        text=True,
    )
    assert up.returncode == 0, f"upgrade --sql failed:\n{up.stderr}"
    assert "cache_creation_5m_prompt_tokens" in up.stdout
    assert "cache_creation_1h_prompt_tokens" in up.stdout
    assert "ck_usage_logs_non_negative" in up.stdout
    assert "ck_attempt_tokens_cost" in up.stdout

    down = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "d7e8f9a0b1c6:c6d7e8f9a0b5", "--sql"],
        cwd=str(API_DIR),
        capture_output=True,
        text=True,
    )
    assert down.returncode == 0, f"downgrade --sql failed:\n{down.stderr}"
    assert "DROP COLUMN cache_creation_1h_prompt_tokens" in down.stdout
    assert "DROP COLUMN cache_creation_5m_prompt_tokens" in down.stdout
