"""Organization-scoped LLM provider entitlement resolution and trial/paid isolation.

Enforces strict separation between:
- Free-trial organizations: Groq inference only, gated by active trial window and
  verified Trial AI Credit availability.
- Paid subscriptions: BYOK only (OpenAI, Google Gemini, Anthropic Claude),
  never falling back to Aptlyst-funded Groq or global LLM_PROVIDER defaults.
- Unknown, expired, exhausted, suspended, or misconfigured states: fail closed.
"""

from __future__ import annotations

import enum
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings, validate_deployment_environment
from app.models.billing import OrganizationBillingPeriod
from app.models.subscription import Subscription, SubscriptionStatus
from app.services.billing.pricing import GROQ_GPT_OSS_120B_PRICING
from app.services.llm.base import BaseLLMProvider, LLMConfigurationError
from app.services.llm.groq import GroqProvider

logger = logging.getLogger(__name__)

TRIAL_ALLOWED_PROVIDERS: frozenset[str] = frozenset({"groq"})
SUPPORTED_BYOK_PROVIDERS: frozenset[str] = frozenset({"openai", "gemini", "claude"})
MANAGED_GEMINI_ALLOWED_PROVIDERS: frozenset[str] = frozenset({"gemini"})
AUTHORITATIVE_TRIAL_GROQ_MODEL: str = GROQ_GPT_OSS_120B_PRICING.model_name


class InferenceEntitlementMode(str, enum.Enum):
    """Permitted inference mode resolved for an organization."""

    TRIAL_GROQ = "TRIAL_GROQ"
    PAID_BYOK = "PAID_BYOK"
    PAID_MANAGED_GEMINI = "PAID_MANAGED_GEMINI"
    BLOCKED = "BLOCKED"


class TrialCreditStatus(str, enum.Enum):
    """Explicit tri-state status for Trial AI Credits (no invented balances)."""

    AVAILABLE = "AVAILABLE"
    EXHAUSTED = "EXHAUSTED"
    UNKNOWN = "UNKNOWN"


class EntitlementBlockReason(str, enum.Enum):
    """Sanitized server-side reason why organization inference is blocked."""

    MISSING_ORGANIZATION_CONTEXT = "MISSING_ORGANIZATION_CONTEXT"
    TENANT_MISMATCH = "TENANT_MISMATCH"
    NO_ACTIVE_BILLING_PERIOD = "NO_ACTIVE_BILLING_PERIOD"
    BILLING_PERIOD_BLOCKED = "BILLING_PERIOD_BLOCKED"
    TRIAL_EXPIRED = "TRIAL_EXPIRED"
    TRIAL_CREDITS_EXHAUSTED = "TRIAL_CREDITS_EXHAUSTED"
    TRIAL_CREDITS_UNKNOWN = "TRIAL_CREDITS_UNKNOWN"
    SUBSCRIPTION_INACTIVE = "SUBSCRIPTION_INACTIVE"
    SUBSCRIPTION_NOT_FOUND = "SUBSCRIPTION_NOT_FOUND"
    GRACE_PERIOD_EXPIRED = "GRACE_PERIOD_EXPIRED"
    UNKNOWN_SUBSCRIPTION_STATE = "UNKNOWN_SUBSCRIPTION_STATE"
    BYOK_PROVIDER_NOT_CONFIGURED = "BYOK_PROVIDER_NOT_CONFIGURED"
    MANAGED_GEMINI_NOT_CONFIGURED = "MANAGED_GEMINI_NOT_CONFIGURED"
    MANAGED_CREDITS_EXHAUSTED = "MANAGED_CREDITS_EXHAUSTED"
    UNSUPPORTED_PROVIDER = "UNSUPPORTED_PROVIDER"
    ENVIRONMENT_PROVENANCE_INVALID = "ENVIRONMENT_PROVENANCE_INVALID"
    RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED"


@dataclass(frozen=True)
class BYOKProviderConfig:
    """Future-compatible descriptor for an organization's validated BYOK provider."""

    provider_name: str
    model_name: str
    has_valid_key: bool = False


@dataclass(frozen=True)
class ManagedGeminiConfig:
    """Explicit server-derived configuration for paid managed Gemini inference."""

    model_name: str
    thinking_level: str | None = None


@dataclass(frozen=True)
class OrganizationEntitlement:
    """Authoritative server-side LLM entitlement decision for an organization."""

    mode: InferenceEntitlementMode
    organization_id: uuid.UUID | None
    permitted_providers: frozenset[str] = frozenset()
    block_reason: EntitlementBlockReason | None = None
    message: str = ""
    is_trial: bool = False
    is_paid: bool = False
    byok_config: BYOKProviderConfig | None = None
    managed_gemini_config: ManagedGeminiConfig | None = None

    @property
    def is_allowed(self) -> bool:
        return self.mode != InferenceEntitlementMode.BLOCKED


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _blocked(
    organization_id: uuid.UUID | None,
    reason: EntitlementBlockReason,
    message: str,
    *,
    is_trial: bool = False,
    is_paid: bool = False,
) -> OrganizationEntitlement:
    return OrganizationEntitlement(
        mode=InferenceEntitlementMode.BLOCKED,
        organization_id=organization_id,
        permitted_providers=frozenset(),
        block_reason=reason,
        message=message,
        is_trial=is_trial,
        is_paid=is_paid,
    )


async def resolve_organization_llm_entitlement(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID | None,
    expected_tenant_org_id: uuid.UUID | None = None,
    billing_period: OrganizationBillingPeriod | None = None,
    trial_credit_status: TrialCreditStatus | None = None,
    byok_config: BYOKProviderConfig | None = None,
    requested_provider: str | None = None,
    prefer_managed_gemini: bool = False,
    managed_gemini_config: ManagedGeminiConfig | None = None,
    now: datetime | None = None,
) -> OrganizationEntitlement:
    """Resolve permitted LLM inference mode from trusted server-side state.

    Fail-closed guarantees:
    - Missing or mismatched organization/tenant context -> BLOCKED.
    - Missing, inactive, or blocked billing period -> BLOCKED.
    - Paid subscription without valid BYOK provider config -> BLOCKED (never Groq).
    - Paid subscription in canceled/unpaid/paused/incomplete/expired-grace -> BLOCKED.
    - Free trial with expired window, exhausted credits, or unknown credits -> BLOCKED.
    - Requested provider outside the organization's permitted set -> BLOCKED.
    """
    current_time = now or datetime.now(timezone.utc)

    # 1. Organization and tenant context validation
    if organization_id is None or not isinstance(organization_id, uuid.UUID):
        return _blocked(
            None,
            EntitlementBlockReason.MISSING_ORGANIZATION_CONTEXT,
            "Organization context is missing or invalid; inference blocked.",
        )

    if expected_tenant_org_id is not None and expected_tenant_org_id != organization_id:
        return _blocked(
            organization_id,
            EntitlementBlockReason.TENANT_MISMATCH,
            "Tenant context does not match organization ownership; inference blocked.",
        )

    # 2. Active billing period validation
    period = billing_period
    if period is None:
        stmt_bp = select(OrganizationBillingPeriod).where(
            OrganizationBillingPeriod.organization_id == organization_id,
            OrganizationBillingPeriod.is_active == True,
        )
        period = (await db.execute(stmt_bp)).scalar_one_or_none()

    if period is None or not period.is_active:
        return _blocked(
            organization_id,
            EntitlementBlockReason.NO_ACTIVE_BILLING_PERIOD,
            "No active billing period found for organization.",
        )

    if period.organization_id != organization_id:
        return _blocked(
            organization_id,
            EntitlementBlockReason.TENANT_MISMATCH,
            "Billing period does not belong to the requesting organization.",
        )

    if period.is_blocked:
        return _blocked(
            organization_id,
            EntitlementBlockReason.BILLING_PERIOD_BLOCKED,
            "Organization billing period is blocked.",
        )

    # 3. Validate deployment environment provenance (ADR-006)
    try:
        _, is_prod = validate_deployment_environment(getattr(settings, "environment", None))
    except ValueError:
        return _blocked(
            organization_id,
            EntitlementBlockReason.ENVIRONMENT_PROVENANCE_INVALID,
            "Deployment environment provenance is invalid; failing closed.",
        )

    required_sub_env = "live" if is_prod else "test"

    def _is_sub_env_eligible(sub_obj: Subscription) -> bool:
        raw_env = getattr(sub_obj, "environment", None)
        sub_env = raw_env.strip().lower() if isinstance(raw_env, str) else ""
        return sub_env == required_sub_env

    sub_where = [
        Subscription.organization_id == organization_id,
        Subscription.environment == required_sub_env,
    ]

    stmt_subs = (
        select(Subscription)
        .where(*sub_where)
        .order_by(Subscription.created_at.desc())
    )
    all_subs = [
        s for s in (await db.execute(stmt_subs)).scalars().all() if _is_sub_env_eligible(s)
    ]

    normalized_period_tier = (period.plan_tier or "").strip().lower()
    if not normalized_period_tier:
        return _blocked(
            organization_id,
            EntitlementBlockReason.UNKNOWN_SUBSCRIPTION_STATE,
            "Organization plan tier is missing; failing closed.",
        )

    has_paid_sub = any(
        (s.plan_tier or "").strip().lower() != "free"
        and s.status in (SubscriptionStatus.active, SubscriptionStatus.past_due)
        for s in all_subs
    )
    is_paid_account = normalized_period_tier != "free" or has_paid_sub

    # 4. Paid Subscription -> BYOK Only (never Groq)
    if is_paid_account:
        eligible_paid_subs = [
            s
            for s in all_subs
            if s.status in (SubscriptionStatus.active, SubscriptionStatus.past_due)
        ]
        if len(eligible_paid_subs) > 1:
            return _blocked(
                organization_id,
                EntitlementBlockReason.RECONCILIATION_REQUIRED,
                "Multiple active/past-due subscriptions found; reconciliation required.",
                is_paid=True,
            )

        if len(eligible_paid_subs) == 0:
            if all_subs:
                return _blocked(
                    organization_id,
                    EntitlementBlockReason.SUBSCRIPTION_INACTIVE,
                    "Paid subscription is not active.",
                    is_paid=True,
                )
            return _blocked(
                organization_id,
                EntitlementBlockReason.SUBSCRIPTION_NOT_FOUND,
                "Paid account requires an active subscription record.",
                is_paid=True,
            )

        sub = eligible_paid_subs[0]
        if sub.status == SubscriptionStatus.past_due:
            if sub.past_due_since is None:
                return _blocked(
                    organization_id,
                    EntitlementBlockReason.GRACE_PERIOD_EXPIRED,
                    "Past-due subscription missing grace anchor; failing closed.",
                    is_paid=True,
                )
            grace_deadline = _ensure_utc(sub.past_due_since) + timedelta(
                days=settings.billing_grace_period_days
            )
            if current_time >= grace_deadline:
                return _blocked(
                    organization_id,
                    EntitlementBlockReason.GRACE_PERIOD_EXPIRED,
                    "Subscription past-due grace period has expired.",
                    is_paid=True,
                )

        if prefer_managed_gemini:
            sub_tier = (sub.plan_tier or "").strip().lower()
            if not sub_tier or sub_tier == "free":
                return _blocked(
                    organization_id,
                    EntitlementBlockReason.SUBSCRIPTION_INACTIVE,
                    "Paid managed Gemini inference requires an active paid subscription tier.",
                    is_paid=True,
                )
            if period.period_end is None or current_time >= _ensure_utc(period.period_end):
                return _blocked(
                    organization_id,
                    EntitlementBlockReason.SUBSCRIPTION_INACTIVE,
                    "Organization billing period has expired.",
                    is_paid=True,
                )
            if getattr(sub, "dispute_frozen", False) is True:
                return _blocked(
                    organization_id,
                    EntitlementBlockReason.RECONCILIATION_REQUIRED,
                    "Paid AI access is temporarily restricted while a payment dispute is under review.",
                    is_paid=True,
                )
            if sub.status == SubscriptionStatus.active and (
                sub.current_period_end is None
                or current_time >= _ensure_utc(sub.current_period_end)
            ):
                return _blocked(
                    organization_id,
                    EntitlementBlockReason.SUBSCRIPTION_INACTIVE,
                    "Paid subscription period has expired.",
                    is_paid=True,
                )
            if requested_provider is not None:
                req_p = requested_provider.strip().lower()
                if req_p not in MANAGED_GEMINI_ALLOWED_PROVIDERS:
                    return _blocked(
                        organization_id,
                        EntitlementBlockReason.UNSUPPORTED_PROVIDER,
                        f"Provider '{req_p}' is not permitted for paid managed Gemini inference.",
                        is_paid=True,
                    )
            if (
                managed_gemini_config is None
                or not isinstance(managed_gemini_config.model_name, str)
                or not managed_gemini_config.model_name.strip()
            ):
                return _blocked(
                    organization_id,
                    EntitlementBlockReason.MANAGED_GEMINI_NOT_CONFIGURED,
                    "Paid managed Gemini inference is not configured for this chatbot.",
                    is_paid=True,
                )
            return OrganizationEntitlement(
                mode=InferenceEntitlementMode.PAID_MANAGED_GEMINI,
                organization_id=organization_id,
                permitted_providers=MANAGED_GEMINI_ALLOWED_PROVIDERS,
                is_paid=True,
                managed_gemini_config=managed_gemini_config,
            )

        if requested_provider is not None:
            req_p = requested_provider.strip().lower()
            if req_p not in SUPPORTED_BYOK_PROVIDERS:
                return _blocked(
                    organization_id,
                    EntitlementBlockReason.UNSUPPORTED_PROVIDER,
                    f"Provider '{req_p}' is not permitted for paid BYOK accounts.",
                    is_paid=True,
                )

        if byok_config is None or not byok_config.has_valid_key:
            return _blocked(
                organization_id,
                EntitlementBlockReason.BYOK_PROVIDER_NOT_CONFIGURED,
                "Paid subscription requires a valid BYOK provider API key under Settings -> AI Providers.",
                is_paid=True,
            )

        configured_provider = byok_config.provider_name.strip().lower()
        if configured_provider not in SUPPORTED_BYOK_PROVIDERS:
            return _blocked(
                organization_id,
                EntitlementBlockReason.UNSUPPORTED_PROVIDER,
                f"Configured BYOK provider '{configured_provider}' is not supported.",
                is_paid=True,
            )

        return OrganizationEntitlement(
            mode=InferenceEntitlementMode.PAID_BYOK,
            organization_id=organization_id,
            permitted_providers=SUPPORTED_BYOK_PROVIDERS,
            is_paid=True,
            byok_config=byok_config,
        )

    # 5. Free Trial -> Groq Only
    if normalized_period_tier != "free":
        return _blocked(
            organization_id,
            EntitlementBlockReason.UNKNOWN_SUBSCRIPTION_STATE,
            "Unrecognized organization plan tier; failing closed.",
        )

    # Check subscription state if a trial/free subscription record exists
    if all_subs:
        latest_sub = all_subs[0]
        if latest_sub.status in (
            SubscriptionStatus.canceled,
            SubscriptionStatus.unpaid,
            SubscriptionStatus.paused,
            SubscriptionStatus.incomplete,
            SubscriptionStatus.incomplete_expired,
            SubscriptionStatus.past_due,
        ):
            return _blocked(
                organization_id,
                EntitlementBlockReason.SUBSCRIPTION_INACTIVE,
                "Trial subscription is inactive or expired.",
                is_trial=True,
            )
        if latest_sub.status == SubscriptionStatus.trialing:
            if (
                latest_sub.current_period_end is None
                or current_time >= _ensure_utc(latest_sub.current_period_end)
            ):
                return _blocked(
                    organization_id,
                    EntitlementBlockReason.TRIAL_EXPIRED,
                    "Free trial period has expired.",
                    is_trial=True,
                )

    if period.period_end is None or current_time >= _ensure_utc(period.period_end):
        return _blocked(
            organization_id,
            EntitlementBlockReason.TRIAL_EXPIRED,
            "Free trial billing period has expired.",
            is_trial=True,
        )

    if requested_provider is not None:
        req_p = requested_provider.strip().lower()
        if req_p not in TRIAL_ALLOWED_PROVIDERS:
            return _blocked(
                organization_id,
                EntitlementBlockReason.UNSUPPORTED_PROVIDER,
                f"Provider '{req_p}' is not permitted during free trial (Groq only).",
                is_trial=True,
            )

    effective_credit_status = trial_credit_status or TrialCreditStatus.UNKNOWN
    if effective_credit_status == TrialCreditStatus.EXHAUSTED:
        return _blocked(
            organization_id,
            EntitlementBlockReason.TRIAL_CREDITS_EXHAUSTED,
            "Trial AI Credits are exhausted. Upgrade to a paid plan and configure BYOK.",
            is_trial=True,
        )
    if effective_credit_status != TrialCreditStatus.AVAILABLE:
        return _blocked(
            organization_id,
            EntitlementBlockReason.TRIAL_CREDITS_UNKNOWN,
            "Trial AI Credit eligibility could not be verified; failing closed.",
            is_trial=True,
        )

    return OrganizationEntitlement(
        mode=InferenceEntitlementMode.TRIAL_GROQ,
        organization_id=organization_id,
        permitted_providers=TRIAL_ALLOWED_PROVIDERS,
        is_trial=True,
    )


def resolve_provider_for_entitlement(
    entitlement: OrganizationEntitlement,
    *,
    byok_provider_factory: Callable[[BYOKProviderConfig], BaseLLMProvider] | None = None,
    managed_gemini_provider_factory: Callable[[ManagedGeminiConfig], BaseLLMProvider] | None = None,
) -> BaseLLMProvider:
    """Instantiate a permitted provider solely from a verified OrganizationEntitlement.

    Never falls back to global settings.llm_provider or Groq for paid accounts.
    """
    if not entitlement.is_allowed:
        raise LLMConfigurationError(
            entitlement.message or "Organization is not entitled to perform AI inference."
        )

    if entitlement.mode == InferenceEntitlementMode.TRIAL_GROQ:
        api_key = settings.groq_api_key.get_secret_value().strip()
        if not api_key:
            raise LLMConfigurationError(
                "Groq API key is not configured for trial inference."
            )
        trial_model = (AUTHORITATIVE_TRIAL_GROQ_MODEL or "").strip()
        if not trial_model:
            raise LLMConfigurationError(
                "Authoritative trial Groq model is not configured."
            )
        return GroqProvider(
            api_key=api_key,
            model_name=trial_model,
        )

    if entitlement.mode == InferenceEntitlementMode.PAID_BYOK:
        if entitlement.byok_config is None or not entitlement.byok_config.has_valid_key:
            raise LLMConfigurationError(
                "Paid subscription requires a validated BYOK provider key."
            )
        if byok_provider_factory is None:
            raise LLMConfigurationError(
                f"BYOK provider adapter for '{entitlement.byok_config.provider_name}' is not yet available."
            )
        resolved = byok_provider_factory(entitlement.byok_config)
        if resolved.provider_name not in SUPPORTED_BYOK_PROVIDERS:
            raise LLMConfigurationError(
                f"Resolved BYOK provider '{resolved.provider_name}' is not permitted for paid accounts."
            )
        return resolved

    if entitlement.mode == InferenceEntitlementMode.PAID_MANAGED_GEMINI:
        cfg = entitlement.managed_gemini_config
        if cfg is None or not isinstance(cfg.model_name, str) or not cfg.model_name.strip():
            raise LLMConfigurationError(
                "Paid managed Gemini inference requires explicit model configuration."
            )
        if managed_gemini_provider_factory is None:
            raise LLMConfigurationError(
                "Managed Gemini provider factory is not configured."
            )
        resolved = managed_gemini_provider_factory(cfg)
        if resolved.provider_name not in MANAGED_GEMINI_ALLOWED_PROVIDERS:
            raise LLMConfigurationError(
                f"Resolved managed provider '{resolved.provider_name}' is not permitted for PAID_MANAGED_GEMINI."
            )
        return resolved

    raise LLMConfigurationError("Unsupported entitlement mode; failing closed.")


async def require_paid_byok_management_entitlement(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID | None,
    billing_period: OrganizationBillingPeriod | None = None,
    now: datetime | None = None,
) -> OrganizationEntitlement:
    """Authorize whether an organization may validate, add, or replace BYOK credentials.

    Separate from inference entitlement resolution because a paid organization must
    be able to configure its first BYOK key before inference becomes eligible.
    """
    current_time = now or datetime.now(timezone.utc)

    if organization_id is None or not isinstance(organization_id, uuid.UUID):
        return _blocked(
            None,
            EntitlementBlockReason.MISSING_ORGANIZATION_CONTEXT,
            "Organization context is missing or invalid.",
        )

    period = billing_period
    if period is None:
        stmt_bp = select(OrganizationBillingPeriod).where(
            OrganizationBillingPeriod.organization_id == organization_id,
            OrganizationBillingPeriod.is_active == True,
        )
        period = (await db.execute(stmt_bp)).scalar_one_or_none()

    if period is None or not period.is_active:
        return _blocked(
            organization_id,
            EntitlementBlockReason.NO_ACTIVE_BILLING_PERIOD,
            "No active billing period found for organization.",
        )
    if period.organization_id != organization_id:
        return _blocked(
            organization_id,
            EntitlementBlockReason.TENANT_MISMATCH,
            "Billing period does not belong to the requesting organization.",
        )
    if period.is_blocked:
        return _blocked(
            organization_id,
            EntitlementBlockReason.BILLING_PERIOD_BLOCKED,
            "Organization billing period is blocked.",
        )
    if period.period_end is None or current_time >= _ensure_utc(period.period_end):
        return _blocked(
            organization_id,
            EntitlementBlockReason.SUBSCRIPTION_INACTIVE,
            "Organization billing period has expired.",
        )

    normalized_period_tier = (period.plan_tier or "").strip().lower()
    if not normalized_period_tier:
        return _blocked(
            organization_id,
            EntitlementBlockReason.UNKNOWN_SUBSCRIPTION_STATE,
            "Organization plan tier is missing; failing closed.",
        )
    if normalized_period_tier == "free":
        return _blocked(
            organization_id,
            EntitlementBlockReason.SUBSCRIPTION_INACTIVE,
            "BYOK configuration requires an active paid subscription.",
            is_trial=True,
        )

    try:
        _, is_prod = validate_deployment_environment(getattr(settings, "environment", None))
    except ValueError:
        return _blocked(
            organization_id,
            EntitlementBlockReason.ENVIRONMENT_PROVENANCE_INVALID,
            "Deployment environment provenance is invalid; failing closed.",
        )

    required_sub_env = "live" if is_prod else "test"

    def _is_sub_env_eligible(sub_obj: Subscription) -> bool:
        raw_env = getattr(sub_obj, "environment", None)
        sub_env = raw_env.strip().lower() if isinstance(raw_env, str) else ""
        return sub_env == required_sub_env

    sub_where = [
        Subscription.organization_id == organization_id,
        Subscription.environment == required_sub_env,
    ]

    stmt_subs = (
        select(Subscription)
        .where(*sub_where)
        .order_by(Subscription.created_at.desc())
    )
    all_subs = [
        s for s in (await db.execute(stmt_subs)).scalars().all() if _is_sub_env_eligible(s)
    ]

    eligible_subs = [
        s
        for s in all_subs
        if s.status in (SubscriptionStatus.active, SubscriptionStatus.past_due)
        and (s.plan_tier or "").strip().lower() != "free"
    ]
    if len(eligible_subs) > 1:
        return _blocked(
            organization_id,
            EntitlementBlockReason.RECONCILIATION_REQUIRED,
            "Multiple eligible subscriptions found; reconciliation required.",
            is_paid=True,
        )
    if len(eligible_subs) == 0:
        if all_subs:
            return _blocked(
                organization_id,
                EntitlementBlockReason.SUBSCRIPTION_INACTIVE,
                "Paid subscription is not in an eligible state for BYOK management.",
                is_paid=True,
            )
        return _blocked(
            organization_id,
            EntitlementBlockReason.SUBSCRIPTION_NOT_FOUND,
            "Paid subscription record not found.",
            is_paid=True,
        )

    sub = eligible_subs[0]
    if sub.status == SubscriptionStatus.past_due:
        if sub.past_due_since is None:
            return _blocked(
                organization_id,
                EntitlementBlockReason.GRACE_PERIOD_EXPIRED,
                "Past-due subscription missing grace anchor; failing closed.",
                is_paid=True,
            )
        grace_deadline = _ensure_utc(sub.past_due_since) + timedelta(
            days=settings.billing_grace_period_days
        )
        if current_time >= grace_deadline:
            return _blocked(
                organization_id,
                EntitlementBlockReason.GRACE_PERIOD_EXPIRED,
                "Subscription past-due grace period has expired.",
                is_paid=True,
            )

    return OrganizationEntitlement(
        mode=InferenceEntitlementMode.PAID_BYOK,
        organization_id=organization_id,
        permitted_providers=SUPPORTED_BYOK_PROVIDERS,
        is_paid=True,
    )
