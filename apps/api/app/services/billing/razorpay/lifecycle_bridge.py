"""Test-mode Razorpay-to-Billing Lifecycle Bridge (Stage F.6.4).

Translates signature-verified Razorpay **test-mode** webhook events into
durable `InternalBillingEvent` queue entries and dispute lifecycle transitions.

Security & commercial invariants:
- STRICTLY TEST MODE ONLY: rejects any `environment != 'test'` or subscription
  whose persisted environment is not `'test'`.
- Verifies HMAC-SHA256 webhook signature against exact raw bytes FIRST using
  existing `verify_razorpay_webhook_signature(...)`.
- ZERO hardcoded production prices, currencies, top-up quantities, or session-
  pack sizes: callers must pass an explicit `TestModeSkuCatalog`. Missing or
  mismatched SKUs, amounts, or currencies fail closed.
- Only `captured` payments can activate, renew, or grant top-ups/session packs.
  `created`, `authorized`, `failed`, `refunded`, or disputed payments are
  rejected before touching entitlements.
- Duplicate/replayed deliveries delegate to `register_internal_billing_event`
  for durable idempotency and conflict recording.
- `refund.created` / `refund.processed` NEVER auto-refund or auto-revoke
  entitlements; they return `'deferred_requires_support_approval'`.
- `payment.dispute.created` opens an authoritative dispute via
  `open_payment_dispute(...)`.
- ZERO Razorpay API calls, ZERO live credentials, ZERO feature-flag changes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.billing import OrganizationBillingPeriod
from app.models.subscription import Subscription
from app.services.billing.event_queue_service import (
    EventRegistrationResult,
    register_internal_billing_event,
)
from app.services.billing.lifecycle_service import (
    InternalBillingEvent,
    InternalBillingEventType,
)
from app.services.billing.razorpay.webhook_ingress import (
    parse_and_validate_razorpay_envelope,
    verify_razorpay_webhook_signature,
)
from app.services.billing.refunds_and_disputes import (
    open_payment_dispute,
    resolve_payment_dispute,
)

BRIDGE_SOURCE_NAME: str = "razorpay_test_bridge"


class RazorpayBridgeError(Exception):
    """Base sanitized error for the test-mode Razorpay lifecycle bridge."""


class RazorpayBridgeEnvironmentError(RazorpayBridgeError):
    """Raised when an event or subscription is outside test mode."""


class RazorpayBridgeValidationError(RazorpayBridgeError):
    """Raised on invalid payload, uncaptured payment, or mismatched amount/currency/SKU."""


class RazorpayBridgeTenantError(RazorpayBridgeError):
    """Raised when organization, subscription, or billing-period provenance does not match."""


@dataclass(frozen=True)
class TestModePlanSku:
    """Explicit test-mode plan mapping (never mistaken for approved production pricing)."""

    provider_plan_id: str
    plan_tier: Literal["starter", "growth", "agency"]
    expected_amount_minor_units: int
    expected_currency: str


@dataclass(frozen=True)
class TestModeAddOnSku:
    """Explicit test-mode add-on mapping for credit top-ups or prepaid session packs."""

    sku_code: str
    sku_type: Literal["credit_top_up", "session_pack"]
    expected_amount_minor_units: int
    expected_currency: str
    top_up_micro_credits: int | None = None
    session_pack_quantity: int | None = None


@dataclass(frozen=True)
class TestModeSkuCatalog:
    """Controlled test-only SKU catalog (zero hardcoded production prices)."""

    plans: dict[str, TestModePlanSku] = field(default_factory=dict)
    addons: dict[str, TestModeAddOnSku] = field(default_factory=dict)


@dataclass(frozen=True)
class BridgeResult:
    action: Literal[
        "enqueued",
        "replayed",
        "conflict",
        "dispute_opened",
        "dispute_resolved",
        "deferred_requires_support_approval",
        "unsupported_ignored",
    ]
    razorpay_event: str
    event_id: str
    registration: EventRegistrationResult | None = None
    dispute_id: uuid.UUID | None = None
    detail: str = ""


def _parse_utc_epoch(raw_ts: Any) -> datetime:
    if isinstance(raw_ts, bool) or not isinstance(raw_ts, int) or raw_ts <= 0:
        raise RazorpayBridgeValidationError("Webhook created_at must be a positive Unix timestamp.")
    return datetime.fromtimestamp(raw_ts, tz=timezone.utc)


def _extract_payment_entity(payload: dict[str, Any]) -> dict[str, Any]:
    payment = ((payload.get("payload") or {}).get("payment") or {}).get("entity")
    if not isinstance(payment, dict):
        raise RazorpayBridgeValidationError("Missing payment entity in Razorpay webhook payload.")
    return payment


def _verify_captured_payment(
    payment: dict[str, Any],
    *,
    expected_amount: int,
    expected_currency: str,
) -> tuple[str, int, str]:
    payment_id = str(payment.get("id") or "").strip()
    if not payment_id:
        raise RazorpayBridgeValidationError("Payment entity missing payment id.")
    status = str(payment.get("status") or "").strip().lower()
    if status != "captured":
        raise RazorpayBridgeValidationError(
            f"Payment status '{status}' is not eligible for activation or grant (must be 'captured')."
        )
    amount = payment.get("amount")
    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        raise RazorpayBridgeValidationError("Payment amount must be a positive integer (minor units).")
    if amount != expected_amount:
        raise RazorpayBridgeValidationError(
            f"Payment amount mismatch (received {amount}, expected {expected_amount})."
        )
    currency = str(payment.get("currency") or "").strip().upper()
    if currency != expected_currency.strip().upper():
        raise RazorpayBridgeValidationError(
            f"Payment currency mismatch (received '{currency}', expected '{expected_currency.upper()}')."
        )
    return payment_id, amount, currency


async def _resolve_test_subscription_and_period(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    subscription_id: uuid.UUID,
    billing_period_id: uuid.UUID,
) -> tuple[Subscription, OrganizationBillingPeriod]:
    sub = (
        await db.execute(
            select(Subscription).where(
                Subscription.id == subscription_id,
                Subscription.organization_id == organization_id,
            )
        )
    ).scalar_one_or_none()
    if sub is None or sub.organization_id != organization_id:
        raise RazorpayBridgeTenantError("Subscription not found for verified organization.")
    sub_env = (getattr(sub, "environment", "") or "").strip().lower()
    if sub_env != "test":
        raise RazorpayBridgeEnvironmentError(
            f"Refusing non-test subscription environment '{sub_env}' in test-mode bridge."
        )

    period = (
        await db.execute(
            select(OrganizationBillingPeriod).where(
                OrganizationBillingPeriod.id == billing_period_id,
                OrganizationBillingPeriod.organization_id == organization_id,
            )
        )
    ).scalar_one_or_none()
    if period is None or period.organization_id != organization_id:
        raise RazorpayBridgeTenantError("Billing period not found for verified organization.")
    if period.subscription_id is not None and period.subscription_id != sub.id:
        raise RazorpayBridgeTenantError("Billing period does not belong to referenced subscription.")
    return sub, period


def _map_registration_action(reg: EventRegistrationResult) -> Literal["enqueued", "replayed", "conflict"]:
    if reg.outcome.value == "registered":
        return "enqueued"
    if reg.outcome.value == "conflict":
        return "conflict"
    return "replayed"


async def bridge_verified_razorpay_webhook(
    db: AsyncSession,
    *,
    raw_payload: bytes,
    sig_header: str | None,
    environment: str,
    organization_id: uuid.UUID,
    subscription_id: uuid.UUID,
    billing_period_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    sku_catalog: TestModeSkuCatalog,
    previous_billing_period_id: uuid.UUID | None = None,
    sku_code: str | None = None,
) -> BridgeResult:
    """Verify a Razorpay test-mode webhook and bridge it to the durable lifecycle queue."""
    clean_env = (environment or "").strip().lower()
    if clean_env != "test":
        raise RazorpayBridgeEnvironmentError(
            f"Stage F.6.4 bridge is strictly test-mode only (got '{environment}')."
        )

    # 1. Verify HMAC-SHA256 webhook signature on exact raw bytes FIRST.
    verify_razorpay_webhook_signature(raw_payload, sig_header)

    # 2. Parse & validate minimum Razorpay envelope.
    envelope = parse_and_validate_razorpay_envelope(raw_payload)
    event_name = str(envelope.get("event") or "").strip().lower()
    rzp_event_id = str(envelope.get("id") or envelope.get("event_id") or "").strip()
    if not rzp_event_id:
        raise RazorpayBridgeValidationError("Razorpay webhook envelope missing event id.")
    effective_at = _parse_utc_epoch(envelope.get("created_at"))

    # 3. Refunds NEVER auto-apply — support approval is mandatory.
    if event_name in ("refund.created", "refund.processed", "refund.failed"):
        return BridgeResult(
            action="deferred_requires_support_approval",
            razorpay_event=event_name,
            event_id=rzp_event_id,
            detail="External refund event recorded; support approval is required before entitlement changes.",
        )

    # 4. Validate persisted test-mode subscription & billing-period provenance.
    sub, _ = await _resolve_test_subscription_and_period(
        db,
        organization_id=organization_id,
        subscription_id=subscription_id,
        billing_period_id=billing_period_id,
    )

    # 5. Disputes / chargebacks -> authoritative dispute lifecycle (never normal refund).
    if event_name == "payment.dispute.created":
        dispute_entity = ((envelope.get("payload") or {}).get("dispute") or {}).get("entity") or {}
        dispute_ref = str(dispute_entity.get("id") or rzp_event_id).strip()
        dispute = await open_payment_dispute(
            db,
            organization_id=organization_id,
            subscription_id=subscription_id,
            provider="razorpay",
            provider_dispute_id=dispute_ref,
            environment="test",
            reason=str(dispute_entity.get("reason_code") or "razorpay_dispute_created")[:128],
            idempotency_key=f"rzp_dispute:{dispute_ref}",
        )
        return BridgeResult(
            action="dispute_opened",
            razorpay_event=event_name,
            event_id=rzp_event_id,
            dispute_id=dispute.id,
        )

    if event_name in ("payment.dispute.won", "payment.dispute.lost"):
        dispute_entity = ((envelope.get("payload") or {}).get("dispute") or {}).get("entity") or {}
        dispute_id_raw = dispute_entity.get("internal_dispute_id")
        if not dispute_id_raw:
            raise RazorpayBridgeValidationError("Dispute resolution missing internal_dispute_id.")
        outcome: Literal["won", "lost"] = "won" if event_name.endswith(".won") else "lost"
        resolved = await resolve_payment_dispute(
            db,
            organization_id=organization_id,
            dispute_id=uuid.UUID(str(dispute_id_raw)),
            outcome=outcome,
        )
        return BridgeResult(
            action="dispute_resolved",
            razorpay_event=event_name,
            event_id=rzp_event_id,
            dispute_id=resolved.id,
        )

    # 6. Map approved subscription & add-on events to InternalBillingEvent.
    idem_key = f"rzp:{rzp_event_id}"
    internal_event: InternalBillingEvent | None = None

    if event_name in ("subscription.activated", "subscription.charged"):
        payment = _extract_payment_entity(envelope)
        sub_entity = ((envelope.get("payload") or {}).get("subscription") or {}).get("entity") or {}
        plan_id = str(sub_entity.get("plan_id") or sub.provider_plan_id or "").strip()
        plan_sku = sku_catalog.plans.get(plan_id)
        if plan_sku is None:
            raise RazorpayBridgeValidationError(
                f"Unconfigured test-mode plan_id '{plan_id}'; failing closed."
            )
        payment_id, _, _ = _verify_captured_payment(
            payment,
            expected_amount=plan_sku.expected_amount_minor_units,
            expected_currency=plan_sku.expected_currency,
        )
        ev_type = (
            InternalBillingEventType.SUBSCRIPTION_ACTIVATED
            if event_name == "subscription.activated"
            else InternalBillingEventType.SUBSCRIPTION_RENEWED
        )
        internal_event = InternalBillingEvent(
            event_id=uuid.uuid4(),
            event_type=ev_type,
            organization_id=organization_id,
            subscription_id=subscription_id,
            billing_period_id=billing_period_id,
            previous_billing_period_id=previous_billing_period_id,
            plan_tier=plan_sku.plan_tier,
            environment="test",
            effective_at=effective_at,
            idempotency_key=idem_key,
            source_reference=payment_id,
            actor_user_id=actor_user_id,
        )
    elif event_name == "order.paid":
        payment = _extract_payment_entity(envelope)
        notes = payment.get("notes") if isinstance(payment.get("notes"), dict) else {}
        resolved_sku = (sku_code or str(notes.get("sku_code") or "")).strip()
        addon = sku_catalog.addons.get(resolved_sku)
        if addon is None:
            raise RazorpayBridgeValidationError(
                f"Unconfigured test-mode add-on SKU '{resolved_sku}'; failing closed."
            )
        payment_id, _, _ = _verify_captured_payment(
            payment,
            expected_amount=addon.expected_amount_minor_units,
            expected_currency=addon.expected_currency,
        )
        plan_tier = (sub.plan_tier or "starter").strip().lower()
        if plan_tier not in ("starter", "growth", "agency"):
            raise RazorpayBridgeValidationError(
                f"Active paid plan_tier required for add-on purchase (got '{plan_tier}')."
            )
        if addon.sku_type == "credit_top_up":
            internal_event = InternalBillingEvent(
                event_id=uuid.uuid4(),
                event_type=InternalBillingEventType.TOP_UP_PURCHASED,
                organization_id=organization_id,
                subscription_id=subscription_id,
                billing_period_id=billing_period_id,
                plan_tier=plan_tier,  # type: ignore[arg-type]
                environment="test",
                effective_at=effective_at,
                idempotency_key=idem_key,
                source_reference=payment_id,
                actor_user_id=actor_user_id,
                top_up_micro_credits=addon.top_up_micro_credits,
            )
        else:
            internal_event = InternalBillingEvent(
                event_id=uuid.uuid4(),
                event_type=InternalBillingEventType.SESSION_PACK_PURCHASED,
                organization_id=organization_id,
                subscription_id=subscription_id,
                billing_period_id=billing_period_id,
                plan_tier=plan_tier,  # type: ignore[arg-type]
                environment="test",
                effective_at=effective_at,
                idempotency_key=idem_key,
                source_reference=payment_id,
                actor_user_id=actor_user_id,
                session_pack_quantity=addon.session_pack_quantity,
                session_pack_purchase_reference=payment_id,
            )
    elif event_name in (
        "payment.failed",
        "subscription.cancelled",
        "subscription.completed",
        "subscription.resumed",
    ):
        ev_map = {
            "payment.failed": InternalBillingEventType.SUBSCRIPTION_PAYMENT_FAILED,
            "subscription.cancelled": InternalBillingEventType.SUBSCRIPTION_CANCELED,
            "subscription.completed": InternalBillingEventType.SUBSCRIPTION_EXPIRED,
            "subscription.resumed": InternalBillingEventType.SUBSCRIPTION_REACTIVATED,
        }
        plan_tier = (sub.plan_tier or "starter").strip().lower()
        if plan_tier not in ("starter", "growth", "agency"):
            raise RazorpayBridgeValidationError(
                f"Paid plan_tier required for subscription transition (got '{plan_tier}')."
            )
        internal_event = InternalBillingEvent(
            event_id=uuid.uuid4(),
            event_type=ev_map[event_name],
            organization_id=organization_id,
            subscription_id=subscription_id,
            billing_period_id=billing_period_id,
            plan_tier=plan_tier,  # type: ignore[arg-type]
            environment="test",
            effective_at=effective_at,
            idempotency_key=idem_key,
            source_reference=rzp_event_id,
            actor_user_id=actor_user_id,
        )
    else:
        return BridgeResult(
            action="unsupported_ignored",
            razorpay_event=event_name,
            event_id=rzp_event_id,
            detail=f"Razorpay event '{event_name}' is not mapped in Stage F.6.4 test-mode bridge.",
        )

    reg = await register_internal_billing_event(
        db,
        event=internal_event,
        source=BRIDGE_SOURCE_NAME,
        now=effective_at,
    )
    return BridgeResult(
        action=_map_registration_action(reg),
        razorpay_event=event_name,
        event_id=rzp_event_id,
        registration=reg,
    )
