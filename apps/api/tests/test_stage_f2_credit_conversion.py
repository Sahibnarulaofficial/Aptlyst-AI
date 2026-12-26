"""Offline unit and economic verification tests for Stage F.2 credit conversion."""

from __future__ import annotations

import pytest

from app.services.billing.credit_conversion import (
    AGENCY_INCLUDED_CREDITS,
    CANDIDATE_GEMINI_35_FLASH_LITE_SCHEDULE,
    CANDIDATE_GEMINI_HELIUM_SCHEDULE,
    CreditConversionError,
    CreditRateSchedule,
    GROWTH_INCLUDED_CREDITS,
    MAX_MICRO_CREDITS,
    MICRO_CREDITS_PER_CREDIT,
    REFERENCE_CREDITS,
    REFERENCE_INPUT_TOKENS,
    REFERENCE_OUTPUT_TOKENS,
    REFERENCE_TOTAL_TOKENS,
    STARTER_INCLUDED_CREDITS,
    convert_usage_to_micro_credits,
    plan_allowance_micro_credits,
)
from app.services.billing.pricing import InvalidTokenCountError, PricingOverflowError
from app.services.llm.base import LLMUsage


def test_candidate_schedules_remain_inactive() -> None:
    assert CANDIDATE_GEMINI_HELIUM_SCHEDULE.is_active is False
    assert CANDIDATE_GEMINI_35_FLASH_LITE_SCHEDULE.is_active is False
    assert REFERENCE_TOTAL_TOKENS == 2_000_000


def test_reference_usage_mix_exact_costs_and_credits() -> None:
    ref_usage = LLMUsage(
        prompt_tokens=REFERENCE_INPUT_TOKENS,
        completion_tokens=REFERENCE_OUTPUT_TOKENS,
        total_tokens=REFERENCE_TOTAL_TOKENS,
    )

    helium = convert_usage_to_micro_credits(
        schedule=CANDIDATE_GEMINI_HELIUM_SCHEDULE,
        model_name="gemini-helium",
        usage=ref_usage,
    )
    assert helium.total_cost_micros == 12_000_000  # $12.00
    assert helium.input_cost_micros == 750_000      # $0.75
    assert helium.output_cost_micros == 11_250_000  # $11.25
    assert helium.micro_credits == REFERENCE_CREDITS * MICRO_CREDITS_PER_CREDIT

    flash_lite = convert_usage_to_micro_credits(
        schedule=CANDIDATE_GEMINI_35_FLASH_LITE_SCHEDULE,
        model_name="gemini-3.5-flash-lite",
        usage=ref_usage,
    )
    assert flash_lite.total_cost_micros == 3_900_000  # $3.90
    assert flash_lite.input_cost_micros == 150_000    # $0.15
    assert flash_lite.output_cost_micros == 3_750_000 # $3.75
    assert flash_lite.micro_credits == REFERENCE_CREDITS * MICRO_CREDITS_PER_CREDIT


def test_starter_growth_agency_proportional_grants_and_costs() -> None:
    assert plan_allowance_micro_credits(STARTER_INCLUDED_CREDITS) == 1_000_000_000
    assert plan_allowance_micro_credits(GROWTH_INCLUDED_CREDITS) == 2_500_000_000
    assert plan_allowance_micro_credits(AGENCY_INCLUDED_CREDITS) == 5_000_000_000
    assert plan_allowance_micro_credits(AGENCY_INCLUDED_CREDITS) < MAX_MICRO_CREDITS

    for credits, expected_helium_micros, expected_fl_micros in (
        (1_000, 12_000_000, 3_900_000),
        (2_500, 30_000_000, 9_750_000),
        (5_000, 60_000_000, 19_500_000),
    ):
        mult = credits // 1_000
        scaled_in = (REFERENCE_INPUT_TOKENS * credits) // 1_000
        scaled_out = (REFERENCE_OUTPUT_TOKENS * credits) // 1_000
        u = LLMUsage(prompt_tokens=scaled_in, completion_tokens=scaled_out, total_tokens=scaled_in + scaled_out)
        h = convert_usage_to_micro_credits(
            schedule=CANDIDATE_GEMINI_HELIUM_SCHEDULE, model_name="gemini-helium", usage=u
        )
        f = convert_usage_to_micro_credits(
            schedule=CANDIDATE_GEMINI_35_FLASH_LITE_SCHEDULE, model_name="gemini-3.5-flash-lite", usage=u
        )
        assert h.total_cost_micros == expected_helium_micros
        assert f.total_cost_micros == expected_fl_micros
        assert h.micro_credits == credits * MICRO_CREDITS_PER_CREDIT
        assert f.micro_credits == credits * MICRO_CREDITS_PER_CREDIT
        assert mult >= 1


def test_input_only_output_only_and_zero_usage() -> None:
    zero = convert_usage_to_micro_credits(
        schedule=CANDIDATE_GEMINI_HELIUM_SCHEDULE,
        model_name="gemini-helium",
        usage=LLMUsage(),
    )
    assert zero.total_cost_micros == 0
    assert zero.micro_credits == 0

    in_only = convert_usage_to_micro_credits(
        schedule=CANDIDATE_GEMINI_HELIUM_SCHEDULE,
        model_name="gemini-helium",
        usage=LLMUsage(prompt_tokens=1_000, completion_tokens=0, total_tokens=1_000),
    )
    assert in_only.input_cost_micros == 1_500
    assert in_only.output_cost_micros == 0
    assert in_only.micro_credits > 0

    out_only = convert_usage_to_micro_credits(
        schedule=CANDIDATE_GEMINI_HELIUM_SCHEDULE,
        model_name="gemini-helium",
        usage=LLMUsage(prompt_tokens=0, completion_tokens=1_000, total_tokens=1_000),
    )
    assert out_only.input_cost_micros == 0
    assert out_only.output_cost_micros == 7_500
    assert out_only.micro_credits == 5 * in_only.micro_credits


def test_cached_and_thinking_tokens_no_double_counting() -> None:
    # 1,000 prompt tokens of which 800 are cached -> 200 uncached + 800 cached
    u = LLMUsage(
        prompt_tokens=1_000,
        cached_prompt_tokens=800,
        completion_tokens=200,
        thinking_tokens=300,
        total_tokens=1_500,
    )
    res = convert_usage_to_micro_credits(
        schedule=CANDIDATE_GEMINI_HELIUM_SCHEDULE,
        model_name="gemini-helium",
        usage=u,
    )
    assert res.uncached_prompt_tokens == 200
    assert res.cached_prompt_tokens == 800
    assert res.input_cost_micros == 300 + 60  # 200*$1.50/M + 800*$0.075/M
    assert res.output_cost_micros == 3_750    # (200+300)*$7.50/M
    assert res.total_cost_micros == 4_110


def test_missing_usage_invalid_model_and_invalid_counts() -> None:
    with pytest.raises(CreditConversionError):
        convert_usage_to_micro_credits(
            schedule=CANDIDATE_GEMINI_HELIUM_SCHEDULE,
            model_name="gemini-helium",
            usage=None,
        )

    with pytest.raises(CreditConversionError):
        convert_usage_to_micro_credits(
            schedule=CANDIDATE_GEMINI_HELIUM_SCHEDULE,
            model_name="gemini-3.5-flash-lite",
            usage=LLMUsage(prompt_tokens=10),
        )

    with pytest.raises(CreditConversionError):
        plan_allowance_micro_credits(-1)
    with pytest.raises(CreditConversionError):
        plan_allowance_micro_credits(True)  # type: ignore[arg-type]

    # Negative / bool token counts rejected by LLMUsage and converter
    with pytest.raises(ValueError):
        LLMUsage(prompt_tokens=-5)
    with pytest.raises(ValueError):
        LLMUsage(prompt_tokens=True)  # type: ignore[arg-type]


def test_fractional_micro_credit_rounding_and_version_isolation() -> None:
    # 1 input token on gemini-helium -> 1.5 micros -> ceiling 2 micros
    # 2 * 1_000_000_000 / 12_000_000 = 166.666... -> ceiling 167 micro-credits
    res = convert_usage_to_micro_credits(
        schedule=CANDIDATE_GEMINI_HELIUM_SCHEDULE,
        model_name="gemini-helium",
        usage=LLMUsage(prompt_tokens=1, total_tokens=1),
    )
    assert res.total_cost_micros == 2
    assert res.micro_credits == 167

    # Pricing & conversion versions are preserved on output
    v2 = CreditRateSchedule(
        model_name="gemini-helium",
        pricing_version="google-gemini-2027-01-test",
        conversion_version="aptlyst-credits-v2-test",
        input_rate_micros_per_million=3_000_000,
        cached_input_rate_micros_per_million=150_000,
        output_rate_micros_per_million=15_000_000,
        is_active=False,
    )
    r1 = convert_usage_to_micro_credits(
        schedule=CANDIDATE_GEMINI_HELIUM_SCHEDULE,
        model_name="gemini-helium",
        usage=LLMUsage(prompt_tokens=1_000, completion_tokens=1_000, total_tokens=2_000),
    )
    r2 = convert_usage_to_micro_credits(
        schedule=v2,
        model_name="gemini-helium",
        usage=LLMUsage(prompt_tokens=1_000, completion_tokens=1_000, total_tokens=2_000),
    )
    # Proportional doubling of rates preserves identical credit deduction for same mix
    assert r1.pricing_version != r2.pricing_version
    assert r1.conversion_version != r2.conversion_version
    assert r1.total_cost_micros * 2 == r2.total_cost_micros
    assert r1.micro_credits == r2.micro_credits


def test_large_token_counts_and_overflow_protection() -> None:
    huge_schedule = CreditRateSchedule(
        model_name="gemini-test-huge",
        pricing_version="test-v1",
        conversion_version="test-v1",
        input_rate_micros_per_million=10_000_000_000_000_000,
        cached_input_rate_micros_per_million=1_000_000_000_000_000,
        output_rate_micros_per_million=10_000_000_000_000_000,
        is_active=False,
    )
    with pytest.raises(PricingOverflowError):
        convert_usage_to_micro_credits(
            schedule=huge_schedule,
            model_name="gemini-test-huge",
            usage=LLMUsage(prompt_tokens=2_000_000_000, completion_tokens=2_000_000_000, total_tokens=4_000_000_000),
        )
    with pytest.raises(InvalidTokenCountError):
        convert_usage_to_micro_credits(
            schedule=CANDIDATE_GEMINI_HELIUM_SCHEDULE,
            model_name="gemini-helium",
            usage=LLMUsage(prompt_tokens=3_000_000_000),
        )


def test_cache_creation_tokens_rejected_and_cached_exceeding_prompt_rejected() -> None:
    # Ephemeral cache-creation writes must never be silently conflated with reads
    with pytest.raises(CreditConversionError):
        convert_usage_to_micro_credits(
            schedule=CANDIDATE_GEMINI_HELIUM_SCHEDULE,
            model_name="gemini-helium",
            usage=LLMUsage(prompt_tokens=100, cache_creation_5m_prompt_tokens=20, total_tokens=100),
        )
    with pytest.raises(CreditConversionError):
        convert_usage_to_micro_credits(
            schedule=CANDIDATE_GEMINI_HELIUM_SCHEDULE,
            model_name="gemini-helium",
            usage=LLMUsage(prompt_tokens=100, cache_creation_1h_prompt_tokens=20, total_tokens=100),
        )

    # Cached prompt tokens exceeding total prompt tokens rejected
    with pytest.raises(ValueError):
        LLMUsage(prompt_tokens=50, cached_prompt_tokens=60, total_tokens=50)

    # Zero-cost guard: positive billable usage never yields zero micro-credits
    tiny = convert_usage_to_micro_credits(
        schedule=CANDIDATE_GEMINI_35_FLASH_LITE_SCHEDULE,
        model_name="gemini-3.5-flash-lite",
        usage=LLMUsage(prompt_tokens=1, total_tokens=1),
    )
    assert tiny.total_cost_micros >= 1
    assert tiny.micro_credits >= 1

