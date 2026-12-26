"""Schemas for billing and Stripe customer management."""

from datetime import datetime
from typing import Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field


class StripeCustomerOut(BaseModel):
    """Safe representation of an organization's Stripe customer association.

    Guarantees:
    - Never exposes Stripe API secrets, payment methods, or internal payloads.
    - Exposes strictly the organization ID and associated Stripe customer ID.
    """

    model_config = ConfigDict(from_attributes=True)

    organization_id: uuid.UUID
    stripe_customer_id: str


class StripeCheckoutSessionOut(BaseModel):
    """Safe representation of an organization's Stripe Checkout Session.

    Guarantees:
    - Never exposes Stripe secret keys, webhook secrets, payment methods, or internal payloads.
    - Exposes strictly organization_id, session_id, and verified checkout_url.
    """

    model_config = ConfigDict(from_attributes=True)

    organization_id: uuid.UUID
    session_id: str
    checkout_url: str


class BillingPeriodOut(BaseModel):
    """Safe representation of an active billing period and usage accounting."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    period_start: datetime
    period_end: datetime
    plan_tier: str
    monthly_token_quota: int
    tokens_used: int
    tokens_reserved: int
    tokens_remaining: int
    is_blocked: bool
    blocked_reason: str | None = None


class BillingSubscriptionOut(BaseModel):
    """Safe organization billing summary containing subscription and usage details."""

    model_config = ConfigDict(from_attributes=True)

    organization_id: uuid.UUID
    plan_tier: str
    status: str
    current_period_start: datetime | None = None
    current_period_end: datetime | None = None
    cancel_at_period_end: bool = False
    canceled_at: datetime | None = None
    past_due_since: datetime | None = None
    has_stripe_customer: bool = False
    stripe_enabled: bool = False
    billing_period: BillingPeriodOut | None = None


class StripeBillingPortalOut(BaseModel):
    """Safe representation of an organization's Stripe Customer Portal session."""

    model_config = ConfigDict(from_attributes=True)

    organization_id: uuid.UUID
    portal_url: str


class RazorpaySubscriptionCheckoutOut(BaseModel):
    """Safe representation of an organization's Razorpay Subscription Checkout."""

    model_config = ConfigDict(from_attributes=True)

    organization_id: uuid.UUID
    attempt_id: uuid.UUID
    provider: str
    subscription_id: str
    key_id: str
    plan_id: str
    checkout_url: str | None = None
    status: str


class RazorpayCheckoutVerificationIn(BaseModel):
    """Callback parameters received from Razorpay standard checkout."""

    model_config = ConfigDict(from_attributes=True)

    attempt_id: uuid.UUID
    razorpay_payment_id: str
    razorpay_subscription_id: str
    razorpay_signature: str


class RazorpayCheckoutVerificationOut(BaseModel):
    """Safe outcome of a verified Razorpay subscription checkout callback."""

    model_config = ConfigDict(from_attributes=True)

    organization_id: uuid.UUID
    attempt_id: uuid.UUID
    provider: str
    subscription_id: str
    payment_id: str
    status: str
    payment_status: str


# ---------------------------------------------------------------------------
# Stage F.6.2 — Customer-Facing Balance & Usage Read API Schemas
# ---------------------------------------------------------------------------
class CreditPoolBalanceOut(BaseModel):
    """Exact balance summary for a single credit pool (`included` or `purchased`).

    Uses integer micro-credits (`1 Credit = 1,000,000 micro-credits`) and exact
    fixed-scale decimal strings (`"12.345678"`) — never binary floats.
    """

    model_config = ConfigDict(from_attributes=True)

    account_id: uuid.UUID
    pool_type: str
    status: Literal["active", "closing", "closed"]
    granted_micro_credits: int = Field(ge=0)
    granted_credits: str
    consumed_micro_credits: int = Field(ge=0)
    consumed_credits: str
    reserved_micro_credits: int = Field(ge=0)
    reserved_credits: str
    expired_micro_credits: int = Field(ge=0)
    expired_credits: str
    absorbed_overrun_micro_credits: int = Field(ge=0)
    absorbed_overrun_credits: str
    available_micro_credits: int
    available_credits: str
    expired_at: datetime | None = None


class CreditLedgerEntryOut(BaseModel):
    """Customer-safe projection of an immutable credit ledger entry."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    credit_account_id: uuid.UUID
    pool_type: str
    entry_type: str
    amount_micro_credits: int = Field(gt=0)
    amount_credits: str
    provider: str | None = None
    model_name: str | None = None
    conversion_version: str | None = None
    reconciliation_required: bool = False
    reason: str | None = None
    created_at: datetime


class BillingCreditsOut(BaseModel):
    """Read-only Aptlyst Credits balance and optional paginated history."""

    model_config = ConfigDict(from_attributes=True)

    organization_id: uuid.UUID
    billing_period_id: uuid.UUID | None = None
    status: Literal["provisioned", "unprovisioned"]
    ledger_configured: bool
    provisioned: bool
    micro_credits_per_credit: int = 1_000_000
    included: CreditPoolBalanceOut | None = None
    purchased: CreditPoolBalanceOut | None = None
    total_granted_micro_credits: int = 0
    total_granted_credits: str = "0.000000"
    total_consumed_micro_credits: int = 0
    total_consumed_credits: str = "0.000000"
    total_reserved_micro_credits: int = 0
    total_reserved_credits: str = "0.000000"
    total_expired_micro_credits: int = 0
    total_expired_credits: str = "0.000000"
    total_available_micro_credits: int = 0
    total_available_credits: str = "0.000000"
    byok_excluded: bool = True
    entries: list[CreditLedgerEntryOut] = Field(default_factory=list)
    entries_limit: int | None = None
    entries_offset: int | None = None


class SessionAllowanceOut(BaseModel):
    """Included monthly conversation session allowance for the active billing period."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    billing_period_id: uuid.UUID
    granted_sessions: int = Field(ge=0)
    consumed_sessions: int = Field(ge=0)
    remaining_sessions: int = Field(ge=0)
    status: str


class PrepaidSessionPackOut(BaseModel):
    """Active prepaid conversation session pack ordered FIFO."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    purchase_reference: str
    granted_sessions: int = Field(ge=0)
    consumed_sessions: int = Field(ge=0)
    remaining_sessions: int = Field(ge=0)
    status: str
    purchased_at: datetime


class BillingSessionsOut(BaseModel):
    """Read-only conversation session balance (monthly allowance + FIFO prepaid packs)."""

    model_config = ConfigDict(from_attributes=True)

    organization_id: uuid.UUID
    billing_period_id: uuid.UUID | None = None
    period_start: datetime | None = None
    period_end: datetime | None = None
    status: Literal["usable", "inactive_preserved", "unprovisioned"]
    included_allowance_provisioned: bool
    included_allowance: SessionAllowanceOut | None = None
    prepaid_packs: list[PrepaidSessionPackOut] = Field(default_factory=list)
    active_pack_count: int = 0
    included_remaining: int = 0
    prepaid_remaining: int = 0
    total_remaining: int = 0
    usable_now: bool = False
    consumption_order: str = "included_first_then_prepaid_fifo"
    inactivity_preserves_prepaid_packs: bool = True


class BillingTrialOut(BaseModel):
    """Read-only authoritative free-trial status and dashboard access state."""

    model_config = ConfigDict(from_attributes=True)

    organization_id: uuid.UUID
    status: Literal["active", "expired", "superseded_by_paid", "not_started"]
    has_trial: bool
    trial_started_at: datetime | None = None
    trial_ends_at: datetime | None = None
    server_time: datetime
    remaining_seconds: int | None = None
    duration_days: int = 7
    can_read: bool
    can_mutate: bool
    is_read_only: bool
    ai_available: bool
    paid_subscription_active: bool
    trial_inference_provider: str = "groq"
    reason: str


