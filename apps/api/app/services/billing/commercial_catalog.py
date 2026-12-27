"""Centralized Commercial Configuration & Entitlement Catalog (Stage F.6.7).

Single read-only source of truth for **approved** Aptlyst AI commercial rules
and plan entitlements. Reuses existing authoritative constants from:
- `credit_conversion.py` (micro-credit scale, included credits, reference mix)
- `purchased_credits.py` (10-day inactive expiry window)
- `trial_lifecycle.py` (7-day Groq free trial)
- `session_accounting.py` (30-minute session inactivity timeout)

Important invariants:
- NO duplicated billing constants; NO second source of truth for ledger or
  lifecycle state.
- NO invented commercial values: every unapproved parameter (monthly session
  quotas, prices, SKUs, annual discounts, trial allowance, seats, storage,
  crawl limits, fractional-credit display rules, overrun alerts, taxes/VAT) is
  explicitly represented as `None` / unconfigured and listed in
  `UNRESOLVED_COMMERCIAL_DECISIONS`.
- Zero database connections, zero migrations, zero live provider calls, zero
  local proration calculations.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

from app.services.billing.credit_conversion import (
    AGENCY_INCLUDED_CREDITS,
    GROWTH_INCLUDED_CREDITS,
    MICRO_CREDITS_PER_CREDIT,
    REFERENCE_CREDITS,
    REFERENCE_INPUT_TOKENS,
    REFERENCE_OUTPUT_TOKENS,
    REFERENCE_TOTAL_TOKENS,
    STARTER_INCLUDED_CREDITS,
)
from app.services.billing.lifecycle_service import get_approved_included_micro_credits
from app.services.billing.purchased_credits import (
    PURCHASED_EXPIRY_DAYS,
    PURCHASED_EXPIRY_WINDOW,
    PURCHASED_POOL_TYPE,
)
from app.services.billing.session_accounting import SESSION_INACTIVITY_WINDOW
from app.services.billing.trial_lifecycle import (
    FREE_TRIAL_DURATION_DAYS,
    FREE_TRIAL_WINDOW,
    TRIAL_PLAN_TIER,
    TRIAL_PROVIDER_NAME,
)
from app.services.llm.entitlements import SUPPORTED_BYOK_PROVIDERS

PlanTier = Literal["free", "starter", "growth", "agency"]
PaidPlanTier = Literal["starter", "growth", "agency"]

PAID_PLAN_TIERS: tuple[PaidPlanTier, ...] = ("starter", "growth", "agency")
MANAGED_INFERENCE_PROVIDER: str = "gemini"
TRIAL_INFERENCE_PROVIDER: str = "groq"

# Explicit consumption order invariants (read-only documentation/policy constants).
CREDIT_CONSUMPTION_ORDER: tuple[str, str] = ("included", PURCHASED_POOL_TYPE)
SESSION_CONSUMPTION_ORDER: tuple[str, str] = ("included_monthly", "prepaid_pack")

# Explicit plan hierarchy for upgrade/downgrade direction checks.
_PAID_TIER_RANK: dict[PaidPlanTier, int] = {
    "starter": 1,
    "growth": 2,
    "agency": 3,
}


class CommercialCatalogError(ValueError):
    """Raised when querying an unknown plan tier or unconfigured commercial value."""


@dataclass(frozen=True)
class ReferenceUsageMix:
    """Reference usage mix for 1,000 Aptlyst Credits (NOT a guaranteed token bundle)."""

    credits: int = REFERENCE_CREDITS
    input_tokens: int = REFERENCE_INPUT_TOKENS
    output_tokens: int = REFERENCE_OUTPUT_TOKENS
    total_tokens: int = REFERENCE_TOTAL_TOKENS


@dataclass(frozen=True)
class PlanEntitlement:
    """Immutable entitlement specification for a single Aptlyst AI plan tier.

    Fields that are not yet approved by the product owner are explicitly `None`
    and MUST NOT be treated as `0` or unlimited.
    """

    plan_tier: PlanTier
    is_paid: bool
    managed_inference_provider: str | None
    included_credits_per_renewal: int | None
    included_micro_credits_per_renewal: int | None
    unused_included_credits_rollover: bool
    purchased_top_ups_supported: bool
    session_packs_supported: bool
    byok_supported: bool
    byok_deducts_credits: bool
    session_inactivity_window: timedelta
    session_starts_on_first_message_only: bool
    automatic_overage_enabled: bool
    customer_credit_debt_allowed: bool
    # Approved published chatbot limit where explicitly approved (free trial = 1).
    # Paid plan limits remain explicitly unconfigured (`None`) until approved.
    published_chatbot_limit: int | None = None
    # Explicitly unresolved commercial fields (do not invent defaults):
    monthly_session_quota: int | None = None
    price_minor_units: int | None = None
    currency: str | None = None
    trial_duration_days: int | None = None
    trial_payment_method_required: bool | None = None
    trial_usage_allowance: int | None = None
    seat_limit: int | None = None
    storage_limit_bytes: int | None = None
    website_crawl_limit: int | None = None


REFERENCE_USAGE_MIX: ReferenceUsageMix = ReferenceUsageMix()


APPROVED_PLAN_ENTITLEMENTS: dict[PlanTier, PlanEntitlement] = {
    "free": PlanEntitlement(
        plan_tier="free",
        is_paid=False,
        managed_inference_provider=TRIAL_INFERENCE_PROVIDER,
        included_credits_per_renewal=None,
        included_micro_credits_per_renewal=None,
        unused_included_credits_rollover=False,
        purchased_top_ups_supported=False,
        session_packs_supported=False,
        byok_supported=False,
        byok_deducts_credits=False,
        session_inactivity_window=SESSION_INACTIVITY_WINDOW,
        session_starts_on_first_message_only=True,
        automatic_overage_enabled=False,
        customer_credit_debt_allowed=False,
        published_chatbot_limit=1,
        monthly_session_quota=None,  # Unresolved
        trial_duration_days=FREE_TRIAL_DURATION_DAYS,
        trial_payment_method_required=False,
        trial_usage_allowance=None,  # Unresolved
    ),
    "starter": PlanEntitlement(
        plan_tier="starter",
        is_paid=True,
        managed_inference_provider=MANAGED_INFERENCE_PROVIDER,
        included_credits_per_renewal=STARTER_INCLUDED_CREDITS,
        included_micro_credits_per_renewal=STARTER_INCLUDED_CREDITS * MICRO_CREDITS_PER_CREDIT,
        unused_included_credits_rollover=False,
        purchased_top_ups_supported=True,
        session_packs_supported=True,
        byok_supported=True,
        byok_deducts_credits=False,
        session_inactivity_window=SESSION_INACTIVITY_WINDOW,
        session_starts_on_first_message_only=True,
        automatic_overage_enabled=False,
        customer_credit_debt_allowed=False,
        published_chatbot_limit=None,  # Unresolved
        monthly_session_quota=None,  # Unresolved
    ),
    "growth": PlanEntitlement(
        plan_tier="growth",
        is_paid=True,
        managed_inference_provider=MANAGED_INFERENCE_PROVIDER,
        included_credits_per_renewal=GROWTH_INCLUDED_CREDITS,
        included_micro_credits_per_renewal=GROWTH_INCLUDED_CREDITS * MICRO_CREDITS_PER_CREDIT,
        unused_included_credits_rollover=False,
        purchased_top_ups_supported=True,
        session_packs_supported=True,
        byok_supported=True,
        byok_deducts_credits=False,
        session_inactivity_window=SESSION_INACTIVITY_WINDOW,
        session_starts_on_first_message_only=True,
        automatic_overage_enabled=False,
        customer_credit_debt_allowed=False,
        published_chatbot_limit=None,  # Unresolved
        monthly_session_quota=None,  # Unresolved
    ),
    "agency": PlanEntitlement(
        plan_tier="agency",
        is_paid=True,
        managed_inference_provider=MANAGED_INFERENCE_PROVIDER,
        included_credits_per_renewal=AGENCY_INCLUDED_CREDITS,
        included_micro_credits_per_renewal=AGENCY_INCLUDED_CREDITS * MICRO_CREDITS_PER_CREDIT,
        unused_included_credits_rollover=False,
        purchased_top_ups_supported=True,
        session_packs_supported=True,
        byok_supported=True,
        byok_deducts_credits=False,
        session_inactivity_window=SESSION_INACTIVITY_WINDOW,
        session_starts_on_first_message_only=True,
        automatic_overage_enabled=False,
        customer_credit_debt_allowed=False,
        published_chatbot_limit=None,  # Unresolved
        monthly_session_quota=None,  # Unresolved
    ),
}


@dataclass(frozen=True)
class ProductLifecyclePolicy:
    """Explicitly separated expiry and usage policies for add-on products."""

    product_type: Literal["credit_top_up", "session_pack"]
    expires_on_inactivity: bool
    inactivity_expiry_window: timedelta | None
    usable_while_inactive: bool
    balance_preserved_during_inactivity: bool


CREDIT_TOP_UP_POLICY: ProductLifecyclePolicy = ProductLifecyclePolicy(
    product_type="credit_top_up",
    expires_on_inactivity=True,
    inactivity_expiry_window=PURCHASED_EXPIRY_WINDOW,
    usable_while_inactive=False,
    balance_preserved_during_inactivity=True,
)

SESSION_PACK_POLICY: ProductLifecyclePolicy = ProductLifecyclePolicy(
    product_type="session_pack",
    expires_on_inactivity=False,
    inactivity_expiry_window=None,
    usable_while_inactive=False,
    balance_preserved_during_inactivity=True,
)


@dataclass(frozen=True)
class UnresolvedCommercialDecision:
    """Explicitly tracks an unapproved commercial value and what depends on it."""

    key: str
    description: str
    dependent_area: str


UNRESOLVED_COMMERCIAL_DECISIONS: tuple[UnresolvedCommercialDecision, ...] = (
    UnresolvedCommercialDecision(
        key="monthly_session_quotas",
        description="Monthly conversation-session allowances for Starter, Growth, and Agency.",
        dependent_area="Subscription renewal allowance provisioning and dashboard quota display.",
    ),
    UnresolvedCommercialDecision(
        key="subscription_prices",
        description="Approved monthly subscription prices and currencies per plan.",
        dependent_area="Razorpay plan creation, checkout pricing, and public pricing page.",
    ),
    UnresolvedCommercialDecision(
        key="paid_plan_published_chatbot_limits",
        description="Published chatbot counts for Starter, Growth, and Agency (only free trial=1 is approved).",
        dependent_area="Backend chatbot publishing gate enforcement for paid plans.",
    ),
    UnresolvedCommercialDecision(
        key="session_pack_catalog",
        description="Prepaid session-pack SKUs, quantities, and prices.",
        dependent_area="Add-on checkout, Razorpay SKU mapping, and billing UI.",
    ),
    UnresolvedCommercialDecision(
        key="credit_top_up_catalog",
        description="Aptlyst Credit top-up SKUs, quantities, and prices.",
        dependent_area="Top-up checkout, Razorpay SKU mapping, and billing UI.",
    ),
    UnresolvedCommercialDecision(
        key="annual_billing_pricing",
        description="Annual billing prices or discounts.",
        dependent_area="Annual plan toggle and Razorpay annual plan SKUs.",
    ),
    UnresolvedCommercialDecision(
        key="free_trial_usage_allowance",
        description="Exact Groq-powered free-trial usage allowance quantity.",
        dependent_area="Trial quota enforcement before 7-day expiry.",
    ),
    UnresolvedCommercialDecision(
        key="seats_storage_crawl_limits",
        description="Per-plan team seat, storage, and website-crawl limits.",
        dependent_area="Team invites, knowledge-source uploads, and crawler quotas.",
    ),
    UnresolvedCommercialDecision(
        key="additional_plan_feature_restrictions",
        description="Any additional plan-specific feature gates.",
        dependent_area="Feature gating across dashboard and API.",
    ),
    UnresolvedCommercialDecision(
        key="fractional_credit_display_rules",
        description="Rounding and formatting rules for fractional Aptlyst Credits in customer UI.",
        dependent_area="Billing dashboard credit display and usage logs.",
    ),
    UnresolvedCommercialDecision(
        key="overrun_alert_thresholds",
        description="Low-balance or near-quota notification thresholds.",
        dependent_area="Customer usage warning banners and alerts.",
    ),
    UnresolvedCommercialDecision(
        key="tax_vat_invoice_config",
        description="Tax, VAT, GST, and invoice numbering configuration.",
        dependent_area="Checkout totals, Razorpay tax configuration, and receipts.",
    ),
)


def get_plan_entitlement(plan_tier: str) -> PlanEntitlement:
    """Return the immutable approved entitlement specification for `plan_tier`.

    Fails closed with `CommercialCatalogError` on unknown or blank tiers.
    """
    clean = (plan_tier or "").strip().lower()
    entitlement = APPROVED_PLAN_ENTITLEMENTS.get(clean)  # type: ignore[arg-type]
    if entitlement is None:
        raise CommercialCatalogError(f"Unknown plan tier '{plan_tier}'.")
    return entitlement


def get_upgrade_included_credit_delta(from_tier: str, to_tier: str) -> tuple[int, int]:
    """Return exact `(delta_credits, delta_micro_credits)` for an immediate paid upgrade.

    Enforces strictly upward paid-tier transitions (`starter -> growth -> agency`)
    without local proration calculations or clawbacks.
    """
    src = (from_tier or "").strip().lower()
    dst = (to_tier or "").strip().lower()
    if src not in _PAID_TIER_RANK or dst not in _PAID_TIER_RANK:
        raise CommercialCatalogError(
            f"Upgrade delta requires paid tiers ('starter', 'growth', 'agency'); got '{from_tier}' -> '{to_tier}'."
        )
    if _PAID_TIER_RANK[dst] <= _PAID_TIER_RANK[src]:
        raise CommercialCatalogError(
            f"Not an upgrade transition: '{src}' -> '{dst}'."
        )
    delta_micro_credits = (
        get_approved_included_micro_credits(dst)
        - get_approved_included_micro_credits(src)
    )
    delta_credits = delta_micro_credits // MICRO_CREDITS_PER_CREDIT
    return delta_credits, delta_micro_credits


def require_configured_monthly_session_quota(plan_tier: str) -> int:
    """Fail safely when a caller requires a monthly session quota that is still unresolved."""
    ent = get_plan_entitlement(plan_tier)
    if ent.monthly_session_quota is None:
        raise CommercialCatalogError(
            f"Monthly session quota for plan '{ent.plan_tier}' is unconfigured."
        )
    return ent.monthly_session_quota


def require_configured_chatbot_limit(plan_tier: str) -> int:
    """Return approved published chatbot limit or fail safely if still unresolved."""
    ent = get_plan_entitlement(plan_tier)
    if ent.published_chatbot_limit is None:
        raise CommercialCatalogError(
            f"Published chatbot limit for plan '{ent.plan_tier}' is unconfigured."
        )
    return ent.published_chatbot_limit


__all__ = [
    "APPROVED_PLAN_ENTITLEMENTS",
    "CREDIT_CONSUMPTION_ORDER",
    "CREDIT_TOP_UP_POLICY",
    "FREE_TRIAL_DURATION_DAYS",
    "FREE_TRIAL_WINDOW",
    "MANAGED_INFERENCE_PROVIDER",
    "MICRO_CREDITS_PER_CREDIT",
    "PAID_PLAN_TIERS",
    "PURCHASED_EXPIRY_DAYS",
    "PURCHASED_EXPIRY_WINDOW",
    "REFERENCE_USAGE_MIX",
    "SESSION_CONSUMPTION_ORDER",
    "SESSION_INACTIVITY_WINDOW",
    "SESSION_PACK_POLICY",
    "SUPPORTED_BYOK_PROVIDERS",
    "TRIAL_INFERENCE_PROVIDER",
    "TRIAL_PLAN_TIER",
    "TRIAL_PROVIDER_NAME",
    "UNRESOLVED_COMMERCIAL_DECISIONS",
    "CommercialCatalogError",
    "PlanEntitlement",
    "ProductLifecyclePolicy",
    "ReferenceUsageMix",
    "UnresolvedCommercialDecision",
    "get_plan_entitlement",
    "get_upgrade_included_credit_delta",
    "require_configured_chatbot_limit",
    "require_configured_monthly_session_quota",
]
