"""Focused offline tests for Stage F.6.7 Commercial Configuration & Entitlement Catalog."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.services.billing.commercial_catalog import (
    APPROVED_PLAN_ENTITLEMENTS,
    CREDIT_CONSUMPTION_ORDER,
    CREDIT_TOP_UP_POLICY,
    FREE_TRIAL_DURATION_DAYS,
    MANAGED_INFERENCE_PROVIDER,
    MICRO_CREDITS_PER_CREDIT,
    PURCHASED_EXPIRY_DAYS,
    REFERENCE_USAGE_MIX,
    SESSION_CONSUMPTION_ORDER,
    SESSION_INACTIVITY_WINDOW,
    SESSION_PACK_POLICY,
    SUPPORTED_BYOK_PROVIDERS,
    TRIAL_INFERENCE_PROVIDER,
    UNRESOLVED_COMMERCIAL_DECISIONS,
    CommercialCatalogError,
    get_plan_entitlement,
    get_upgrade_included_credit_delta,
    require_configured_chatbot_limit,
    require_configured_monthly_session_quota,
)
from app.services.billing.plan_changes import check_chatbot_publish_eligibility


def test_approved_plan_credit_grants_and_micro_scale() -> None:
    assert MICRO_CREDITS_PER_CREDIT == 1_000_000
    assert REFERENCE_USAGE_MIX.credits == 1_000
    assert REFERENCE_USAGE_MIX.input_tokens == 500_000
    assert REFERENCE_USAGE_MIX.output_tokens == 1_500_000
    assert REFERENCE_USAGE_MIX.total_tokens == 2_000_000

    starter = get_plan_entitlement("starter")
    growth = get_plan_entitlement("growth")
    agency = get_plan_entitlement("agency")
    assert starter.included_credits_per_renewal == 1_000
    assert growth.included_credits_per_renewal == 2_500
    assert agency.included_credits_per_renewal == 5_000
    assert starter.included_micro_credits_per_renewal == 1_000_000_000
    assert growth.included_micro_credits_per_renewal == 2_500_000_000
    assert agency.included_micro_credits_per_renewal == 5_000_000_000

    for ent in (starter, growth, agency):
        assert ent.is_paid is True
        assert ent.managed_inference_provider == MANAGED_INFERENCE_PROVIDER == "gemini"
        assert ent.unused_included_credits_rollover is False
        assert ent.automatic_overage_enabled is False
        assert ent.customer_credit_debt_allowed is False
        assert ent.session_inactivity_window == SESSION_INACTIVITY_WINDOW == timedelta(minutes=30)
        assert ent.session_starts_on_first_message_only is True


def test_trial_separation_and_byok_isolation() -> None:
    free = get_plan_entitlement("free")
    assert free.is_paid is False
    assert free.managed_inference_provider == TRIAL_INFERENCE_PROVIDER == "groq"
    assert free.trial_duration_days == FREE_TRIAL_DURATION_DAYS == 7
    assert free.trial_payment_method_required is False
    assert free.published_chatbot_limit == 1
    assert free.trial_usage_allowance is None  # Unresolved — must not invent a value
    assert free.included_credits_per_renewal is None
    assert free.purchased_top_ups_supported is False
    assert free.session_packs_supported is False
    assert free.byok_supported is False
    assert require_configured_chatbot_limit("free") == 1

    from app.services.billing.lifecycle_service import APPROVED_PLAN_INCLUDED_MICRO_CREDITS
    from app.services.llm.entitlements import SUPPORTED_BYOK_PROVIDERS as CANONICAL_BYOK

    assert SUPPORTED_BYOK_PROVIDERS == CANONICAL_BYOK == frozenset({"openai", "gemini", "claude"})
    for tier in ("starter", "growth", "agency"):
        ent = get_plan_entitlement(tier)
        assert ent.byok_supported is True
        assert ent.byok_deducts_credits is False
        assert ent.included_micro_credits_per_renewal == APPROVED_PLAN_INCLUDED_MICRO_CREDITS[tier]


def test_consumption_order_and_separate_addon_policies() -> None:
    assert CREDIT_CONSUMPTION_ORDER == ("included", "purchased")
    assert SESSION_CONSUMPTION_ORDER == ("included_monthly", "prepaid_pack")

    assert CREDIT_TOP_UP_POLICY.expires_on_inactivity is True
    assert CREDIT_TOP_UP_POLICY.inactivity_expiry_window == timedelta(days=PURCHASED_EXPIRY_DAYS)
    assert PURCHASED_EXPIRY_DAYS == 10
    assert CREDIT_TOP_UP_POLICY.usable_while_inactive is False
    assert CREDIT_TOP_UP_POLICY.balance_preserved_during_inactivity is True

    assert SESSION_PACK_POLICY.expires_on_inactivity is False
    assert SESSION_PACK_POLICY.inactivity_expiry_window is None
    assert SESSION_PACK_POLICY.usable_while_inactive is False
    assert SESSION_PACK_POLICY.balance_preserved_during_inactivity is True


def test_upgrade_credit_deltas_and_invalid_transitions() -> None:
    assert get_upgrade_included_credit_delta("starter", "growth") == (1_500, 1_500_000_000)
    assert get_upgrade_included_credit_delta("growth", "agency") == (2_500, 2_500_000_000)
    assert get_upgrade_included_credit_delta("starter", "agency") == (4_000, 4_000_000_000)

    with pytest.raises(CommercialCatalogError):
        get_upgrade_included_credit_delta("growth", "starter")
    with pytest.raises(CommercialCatalogError):
        get_upgrade_included_credit_delta("starter", "starter")
    with pytest.raises(CommercialCatalogError):
        get_upgrade_included_credit_delta("free", "starter")


def test_unresolved_values_fail_safely_and_are_explicitly_tracked() -> None:
    assert set(APPROVED_PLAN_ENTITLEMENTS.keys()) == {"free", "starter", "growth", "agency"}

    for tier in ("free", "starter", "growth", "agency"):
        ent = get_plan_entitlement(tier)
        assert ent.monthly_session_quota is None
        assert ent.price_minor_units is None
        assert ent.currency is None
        assert ent.seat_limit is None
        assert ent.storage_limit_bytes is None
        assert ent.website_crawl_limit is None
        with pytest.raises(CommercialCatalogError, match="unconfigured"):
            require_configured_monthly_session_quota(tier)

    for tier in ("starter", "growth", "agency"):
        with pytest.raises(CommercialCatalogError, match="unconfigured"):
            require_configured_chatbot_limit(tier)

    with pytest.raises(CommercialCatalogError, match="Unknown plan tier"):
        get_plan_entitlement("enterprise_nonexistent")

    keys = {d.key for d in UNRESOLVED_COMMERCIAL_DECISIONS}
    for required_key in (
        "monthly_session_quotas",
        "subscription_prices",
        "session_pack_catalog",
        "credit_top_up_catalog",
        "annual_billing_pricing",
        "free_trial_usage_allowance",
        "seats_storage_crawl_limits",
        "fractional_credit_display_rules",
        "overrun_alert_thresholds",
        "tax_vat_invoice_config",
    ):
        assert required_key in keys


@pytest.mark.asyncio
async def test_chatbot_publish_limit_helper_reuses_existing_gate_semantics() -> None:
    from unittest.mock import AsyncMock, MagicMock
    import uuid

    res = MagicMock()
    res.scalar_one.return_value = 1
    db = AsyncMock()
    db.execute = AsyncMock(return_value=res)

    free_limit = require_configured_chatbot_limit("free")
    elig = await check_chatbot_publish_eligibility(
        db,
        organization_id=uuid.uuid4(),
        plan_chatbot_limit=free_limit,
    )
    assert elig.allowed is False
    assert elig.reason == "published_chatbot_limit_reached"
    assert elig.existing_bots_preserved is True
