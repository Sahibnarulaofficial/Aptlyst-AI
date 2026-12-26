"""Pure, deterministic, versioned Aptlyst Credits conversion utility (Stage F.2).

ISOLATION CONTRACT:
- Pure integer arithmetic only (zero binary floats, zero I/O, zero DB/runtime coupling).
- NOT connected to `public_chatbots.py`, `orchestrator.py`, `pricing._PRICING_CATALOG`,
  or `billing_ledger.*` SQL RPCs.
- Candidate Gemini schedules are explicitly marked `is_active=False` pending commercial
  model-selection approval.

Scale:
    1 Aptlyst Credit = 1,000,000 micro-credits (fits safely in PostgreSQL BigInteger).

Approved reference usage mix (for 1,000 Aptlyst Credits):
    500,000 input tokens + 1,500,000 output tokens = 2,000,000 total reference tokens.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.services.billing.pricing import (
    InvalidTokenCountError,
    MAX_MICROS_LIMIT,
    PricingOverflowError,
    calculate_token_cost_micros,
    validate_rate,
    validate_token_count,
)
from app.services.llm.base import LLMUsage

# ---------------------------------------------------------------------------
# Approved commercial constants (do not change without explicit approval)
# ---------------------------------------------------------------------------
MICRO_CREDITS_PER_CREDIT: int = 1_000_000
MAX_MICRO_CREDITS: int = MAX_MICROS_LIMIT  # Signed 64-bit PostgreSQL BigInteger max

STARTER_INCLUDED_CREDITS: int = 1_000
GROWTH_INCLUDED_CREDITS: int = 2_500
AGENCY_INCLUDED_CREDITS: int = 5_000

REFERENCE_CREDITS: int = 1_000
REFERENCE_INPUT_TOKENS: int = 500_000
REFERENCE_OUTPUT_TOKENS: int = 1_500_000
REFERENCE_TOTAL_TOKENS: int = REFERENCE_INPUT_TOKENS + REFERENCE_OUTPUT_TOKENS
REFERENCE_MICRO_CREDITS: int = REFERENCE_CREDITS * MICRO_CREDITS_PER_CREDIT


class CreditConversionError(ValueError):
    """Raised when credit conversion inputs or schedules are invalid or missing."""


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise CreditConversionError("Denominator must be positive.")
    if numerator <= 0:
        return 0
    return (numerator + denominator - 1) // denominator


@dataclass(frozen=True)
class CreditRateSchedule:
    """Immutable, versioned rate schedule mapping token usage to micro-credits.

    Both `pricing_version` and `conversion_version` must be captured at
    reservation time so future rate updates only affect new requests.
    """

    model_name: str
    pricing_version: str
    conversion_version: str
    input_rate_micros_per_million: int
    cached_input_rate_micros_per_million: int
    output_rate_micros_per_million: int
    thinking_billed_as_output: bool = True
    is_active: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.model_name, str) or not self.model_name.strip():
            raise CreditConversionError("model_name must be a non-empty string.")
        if not isinstance(self.pricing_version, str) or not self.pricing_version.strip():
            raise CreditConversionError("pricing_version must be a non-empty string.")
        if not isinstance(self.conversion_version, str) or not self.conversion_version.strip():
            raise CreditConversionError("conversion_version must be a non-empty string.")
        if not isinstance(self.thinking_billed_as_output, bool):
            raise CreditConversionError("thinking_billed_as_output must be a boolean.")
        if not isinstance(self.is_active, bool):
            raise CreditConversionError("is_active must be a boolean.")

        validate_rate(self.input_rate_micros_per_million, "input_rate_micros_per_million")
        validate_rate(
            self.cached_input_rate_micros_per_million,
            "cached_input_rate_micros_per_million",
        )
        validate_rate(self.output_rate_micros_per_million, "output_rate_micros_per_million")

        if self.reference_cost_micros <= 0:
            raise CreditConversionError(
                "Reference usage cost for 1,000 credits must be strictly positive."
            )

    @property
    def reference_cost_micros(self) -> int:
        """Exact raw provider cost (micro-dollars) for the approved 1,000-credit reference mix."""
        in_cost = calculate_token_cost_micros(
            REFERENCE_INPUT_TOKENS, self.input_rate_micros_per_million
        )
        out_cost = calculate_token_cost_micros(
            REFERENCE_OUTPUT_TOKENS, self.output_rate_micros_per_million
        )
        total = in_cost + out_cost
        if total > MAX_MICROS_LIMIT:
            raise PricingOverflowError(
                f"Reference cost ({total}) exceeds 64-bit integer limit ({MAX_MICROS_LIMIT})."
            )
        return total


@dataclass(frozen=True)
class CreditConversionResult:
    """Deterministic output of converting actual LLMUsage to micro-credits."""

    model_name: str
    pricing_version: str
    conversion_version: str
    uncached_prompt_tokens: int
    cached_prompt_tokens: int
    completion_tokens: int
    thinking_tokens: int
    input_cost_micros: int
    output_cost_micros: int
    total_cost_micros: int
    micro_credits: int


def convert_usage_to_micro_credits(
    *,
    schedule: CreditRateSchedule,
    model_name: str,
    usage: LLMUsage | None,
) -> CreditConversionResult:
    """Convert actual provider `LLMUsage` into integer micro-credits.

    Guarantees:
    - Pure integer ceiling arithmetic (never uses binary floats).
    - Missing usage (`usage is None`) fails closed with `CreditConversionError`.
    - Cached prompt tokens are NEVER double-counted against uncached prompt tokens.
    - Thinking tokens are billed on the output side when `thinking_billed_as_output=True`,
      and NEVER folded into `prompt_tokens`.
    - Rejects mismatched `model_name`, negative counts, booleans, and int64 overflow.
    """
    if not isinstance(schedule, CreditRateSchedule):
        raise CreditConversionError(
            f"schedule must be a CreditRateSchedule, got {type(schedule).__name__}."
        )
    if not isinstance(model_name, str) or not model_name.strip():
        raise CreditConversionError("model_name must be a non-empty string.")
    if model_name.strip() != schedule.model_name.strip():
        raise CreditConversionError(
            f"Model '{model_name}' does not match schedule model '{schedule.model_name}'."
        )
    if usage is None or not isinstance(usage, LLMUsage):
        raise CreditConversionError(
            "Actual LLMUsage metadata is required; refusing to fabricate zero credits."
        )

    prompt_tokens = validate_token_count(usage.prompt_tokens, "prompt_tokens")
    cached_prompt_tokens = validate_token_count(
        usage.cached_prompt_tokens, "cached_prompt_tokens"
    )
    cache_creation_5m = validate_token_count(
        usage.cache_creation_5m_prompt_tokens, "cache_creation_5m_prompt_tokens"
    )
    cache_creation_1h = validate_token_count(
        usage.cache_creation_1h_prompt_tokens, "cache_creation_1h_prompt_tokens"
    )
    completion_tokens = validate_token_count(usage.completion_tokens, "completion_tokens")
    thinking_tokens = validate_token_count(usage.thinking_tokens, "thinking_tokens")

    if cache_creation_5m > 0 or cache_creation_1h > 0:
        raise CreditConversionError(
            "Managed credit conversion does not support ephemeral cache-creation "
            "write tokens (5m/1h); refusing to conflate cache writes with reads."
        )

    if cached_prompt_tokens > prompt_tokens:
        raise InvalidTokenCountError(
            f"cached_prompt_tokens ({cached_prompt_tokens}) exceeds prompt_tokens ({prompt_tokens})."
        )

    uncached_prompt_tokens = prompt_tokens - cached_prompt_tokens

    uncached_in_cost = calculate_token_cost_micros(
        uncached_prompt_tokens, schedule.input_rate_micros_per_million
    )
    cached_in_cost = calculate_token_cost_micros(
        cached_prompt_tokens, schedule.cached_input_rate_micros_per_million
    )
    input_cost_micros = uncached_in_cost + cached_in_cost

    billed_output_tokens = (
        completion_tokens + thinking_tokens
        if schedule.thinking_billed_as_output
        else completion_tokens
    )
    output_cost_micros = calculate_token_cost_micros(
        billed_output_tokens, schedule.output_rate_micros_per_million
    )
    total_cost_micros = input_cost_micros + output_cost_micros

    if total_cost_micros > MAX_MICROS_LIMIT:
        raise PricingOverflowError(
            f"Total cost ({total_cost_micros}) exceeds 64-bit integer limit ({MAX_MICROS_LIMIT})."
        )

    ref_cost = schedule.reference_cost_micros
    micro_credits = _ceil_div(total_cost_micros * REFERENCE_MICRO_CREDITS, ref_cost)
    if micro_credits > MAX_MICRO_CREDITS:
        raise PricingOverflowError(
            f"Calculated micro_credits ({micro_credits}) exceeds BigInteger limit ({MAX_MICRO_CREDITS})."
        )

    return CreditConversionResult(
        model_name=schedule.model_name,
        pricing_version=schedule.pricing_version,
        conversion_version=schedule.conversion_version,
        uncached_prompt_tokens=uncached_prompt_tokens,
        cached_prompt_tokens=cached_prompt_tokens,
        completion_tokens=completion_tokens,
        thinking_tokens=thinking_tokens,
        input_cost_micros=input_cost_micros,
        output_cost_micros=output_cost_micros,
        total_cost_micros=total_cost_micros,
        micro_credits=micro_credits,
    )


def plan_allowance_micro_credits(credits: int) -> int:
    """Scale an approved whole-credit grant into exact integer micro-credits."""
    if isinstance(credits, bool) or not isinstance(credits, int) or credits < 0:
        raise CreditConversionError("credits must be a non-negative integer.")
    scaled = credits * MICRO_CREDITS_PER_CREDIT
    if scaled > MAX_MICRO_CREDITS:
        raise PricingOverflowError("Scaled credit grant exceeds BigInteger limit.")
    return scaled


# ---------------------------------------------------------------------------
# INACTIVE candidate schedules (verified official Google pricing, Dec 2026).
# Both remain `is_active=False` until explicit production model approval.
# ---------------------------------------------------------------------------
CANDIDATE_GEMINI_HELIUM_SCHEDULE = CreditRateSchedule(
    model_name="gemini-helium",
    pricing_version="google-gemini-2026-12-candidate",
    conversion_version="aptlyst-credits-v1-candidate",
    input_rate_micros_per_million=1_500_000,        # $1.50 / 1M tokens
    cached_input_rate_micros_per_million=75_000,    # $0.075 / 1M tokens
    output_rate_micros_per_million=7_500_000,       # $7.50 / 1M tokens
    thinking_billed_as_output=True,
    is_active=False,
)

CANDIDATE_GEMINI_35_FLASH_LITE_SCHEDULE = CreditRateSchedule(
    model_name="gemini-3.5-flash-lite",
    pricing_version="google-gemini-2026-12-candidate",
    conversion_version="aptlyst-credits-v1-candidate",
    input_rate_micros_per_million=300_000,          # $0.30 / 1M tokens
    cached_input_rate_micros_per_million=30_000,    # $0.03 / 1M tokens
    output_rate_micros_per_million=2_500_000,       # $2.50 / 1M tokens
    thinking_billed_as_output=True,
    is_active=False,
)
