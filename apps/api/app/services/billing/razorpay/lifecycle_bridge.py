"""Test-mode Razorpay-to-Billing Lifecycle Bridge (Stage F.6.4 / F.6.4.1).

Integrates verified Razorpay **test-mode** webhooks with the existing durable
`billing_webhook_events` staging table, `internal_billing_events` queue, and
authoritative dispute lifecycle services.

Security & commercial invariants:
- STRICTLY TEST MODE ONLY: rejects any `environment != 'test'` or subscription
  whose persisted environment is not `'test'`.
- Verifies HMAC-SHA256 webhook signature on exact raw bytes FIRST via existing
  `verify_razorpay_webhook_signature(...)`.
- Uses existing `extract_razorpay_event_id(raw_payload, envelope, event_id_header)`
  supporting `X-Razorpay-Event-Id` with deterministic SHA-256 content fallback.
- Durably stages verified webhooks (including refunds & disputes) in the existing
  `billing_webhook_events` table via `ingest_razorpay_webhook_event(...)` — zero
  competing ingestion pipeline.
- Authoritative tenant provenance: resolves `Subscription` and
  `OrganizationBillingPeriod` from signed payload provider IDs (`subscription.id`
  or `payment.subscription_id`) against persisted DB records. Never trusts
  caller-supplied org/sub/period IDs without matching persisted ownership.
- ZERO hardcoded production prices, currencies, top-up quantities, or session-
  pack sizes: callers supply an explicit `TestModeSkuCatalog`.
- Only `captured` payments activate, renew, or grant top-ups/session packs.
- Refund events are durably staged and return `deferred_requires_support_approval`
  (or `replayed` on duplicate) — NEVER auto-approved or auto-applied.
- Dispute resolution maps external `provider_dispute_id` to persisted
  `billing_disputes`; duplicate or conflicting resolutions never flip terminal
  dispute outcomes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Literal
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings, validate_deployment_environment
from app.models.billing import OrganizationBillingPeriod
from app.models.commercial_lifecycle import BillingDispute
from app.models.organization import OrganizationMember
from app.models.payment import BillingPayment, BillingWebhookEvent
from app.models.subscription import Subscription
from app.models.system_principal import SystemBillingPrincipal
from app.services.billing.event_queue_service import (
    EventRegistrationResult,
    register_internal_billing_event,
)
from app.services.billing.lifecycle_service import (
    InternalBillingEvent,
    InternalBillingEventType,
)
from app.services.billing.razorpay.handler_base import assert_valid_worker_lease
from app.services.billing.razorpay.webhook_engine import (
    ClaimedWebhookEvent,
    RazorpayPayloadValidationError,
    RazorpayScopeMismatchError,
    RazorpayUnknownEventError,
    RazorpayWebhookDispatcher,
    RazorpayWebhookHandler,
    RazorpayWebhookReconciliationConflictError,
    default_razorpay_dispatcher,
)
from app.services.billing.razorpay.webhook_ingress import (
    RazorpayWebhookPayloadConflictError,
    extract_razorpay_event_id,
    ingest_razorpay_webhook_event,
    parse_and_validate_razorpay_envelope,
    verify_razorpay_webhook_signature,
)
from app.services.billing.refunds_and_disputes import (
    open_payment_dispute,
    resolve_payment_dispute,
)

BRIDGE_SOURCE_NAME: str = "razorpay_test_bridge"

# Test-mode bridge event types registered onto the leased webhook dispatcher.
# Excludes subscription.authenticated / subscription.activated / subscription.updated /
# subscription.completed which are owned by agreement_handlers.py.
BRIDGE_WORKER_EVENT_TYPES: tuple[str, ...] = (
    "subscription.charged",
    "payment.failed",
    "subscription.cancelled",
    "subscription.resumed",
    "order.paid",
    "refund.created",
    "refund.processed",
    "refund.failed",
    "payment.dispute.created",
    "payment.dispute.won",
    "payment.dispute.lost",
)


class RazorpayBridgeError(Exception):
    """Base sanitized error for the test-mode Razorpay lifecycle bridge."""


class RazorpayBridgeEnvironmentError(RazorpayBridgeError):
    """Raised when an event or subscription is outside test mode."""


class RazorpayBridgeValidationError(RazorpayBridgeError):
    """Raised on invalid payload, uncaptured payment, or mismatched amount/currency/SKU."""


class RazorpayBridgeTenantError(RazorpayBridgeError):
    """Raised when organization, subscription, or billing-period provenance fails."""


class RazorpayBridgeConfigurationError(RazorpayBridgeError):
    """Raised when test-mode bridge bootstrap configuration is missing or invalid."""


class RazorpayBridgeActorAuthorizationError(RazorpayBridgeConfigurationError):
    """Raised when the configured bridge system actor is missing, invalid, or unauthorized."""


# Explicit subset allowlist of supported currencies for the test-mode SKU catalog.
# NOTE: This is NOT the complete ISO 4217 catalogue; it permits only explicitly
# supported test-catalog currency codes and rejects arbitrary 3-letter strings.
SUPPORTED_TEST_CATALOG_CURRENCIES: frozenset[str] = frozenset({
    "AED",
    "AUD",
    "CAD",
    "EUR",
    "GBP",
    "INR",
    "JPY",
    "SGD",
    "USD",
})


def _validate_test_catalog_currency(raw_currency: Any, context: str) -> str:
    currency = str(raw_currency or "").strip().upper()
    if currency not in SUPPORTED_TEST_CATALOG_CURRENCIES:
        raise RazorpayBridgeConfigurationError(
            f"{context} expected_currency '{raw_currency}' is not in the supported test-catalog currency set."
        )
    return currency


@dataclass(frozen=True)
class TrustedBillingBridgeActor:
    """Server-verified system billing actor following VerifiedTenantContext.source='system_billing'."""

    actor_user_id: uuid.UUID
    source: Literal["system_billing"] = "system_billing"
    designated_role: Literal["razorpay_test_bridge_worker"] = "razorpay_test_bridge_worker"

    def __post_init__(self) -> None:
        if not isinstance(self.actor_user_id, uuid.UUID) or self.actor_user_id == uuid.UUID(int=0):
            raise RazorpayBridgeActorAuthorizationError(
                "TrustedBillingBridgeActor requires a non-nil UUID."
            )
        if self.source != "system_billing":
            raise RazorpayBridgeActorAuthorizationError(
                "TrustedBillingBridgeActor source must be 'system_billing'."
            )
        if self.designated_role != "razorpay_test_bridge_worker":
            raise RazorpayBridgeActorAuthorizationError(
                "TrustedBillingBridgeActor designated_role must be 'razorpay_test_bridge_worker'."
            )


async def verify_trusted_bridge_actor(
    db: AsyncSession,
    actor: TrustedBillingBridgeActor | uuid.UUID,
    *,
    expected_environment: str = "test",
    expected_role: Literal["razorpay_test_bridge_worker"] = "razorpay_test_bridge_worker",
) -> TrustedBillingBridgeActor:
    """Verify at runtime (never cached, never at import time) against persisted authority.

    Checks in order (all fail closed):
    1. Valid non-nil UUID with `source='system_billing'` and expected `designated_role`.
    2. Authoritative `public.system_billing_principals` record exists.
    3. Principal is `status='active'` and `revoked_at IS NULL` (revocation takes effect
       immediately on subsequent event processing).
    4. `principal_type` and `designated_role` match `expected_role`.
    5. `environment` matches `expected_environment`.
    6. Defense-in-depth: UUID is NOT present as an ordinary `organization_members` row.
    """
    trusted = (
        actor
        if isinstance(actor, TrustedBillingBridgeActor)
        else TrustedBillingBridgeActor(actor_user_id=actor, designated_role=expected_role)
    )
    principal = (
        await db.execute(
            select(SystemBillingPrincipal).where(
                SystemBillingPrincipal.id == trusted.actor_user_id
            )
        )
    ).scalar_one_or_none()
    if principal is None:
        raise RazorpayBridgeActorAuthorizationError(
            "Configured bridge system actor is not registered in system_billing_principals."
        )
    if principal.status != "active" or principal.revoked_at is not None:
        raise RazorpayBridgeActorAuthorizationError(
            "Configured bridge system actor is revoked and cannot authorize billing operations."
        )
    if (
        principal.principal_type != expected_role
        or principal.designated_role != expected_role
    ):
        raise RazorpayBridgeActorAuthorizationError(
            f"Configured bridge system actor has unauthorized role/type "
            f"('{principal.principal_type}'/'{principal.designated_role}'); expected '{expected_role}'."
        )
    if (principal.environment or "").strip().lower() != expected_environment.strip().lower():
        raise RazorpayBridgeActorAuthorizationError(
            f"Configured bridge system actor environment '{principal.environment}' "
            f"does not match required environment '{expected_environment}'."
        )

    member_row = (
        await db.execute(
            select(OrganizationMember.user_id)
            .where(OrganizationMember.user_id == trusted.actor_user_id)
            .limit(1)
        )
    ).scalar_one_or_none()
    if member_row is not None:
        raise RazorpayBridgeActorAuthorizationError(
            "Configured bridge system actor belongs to an ordinary organization member "
            "and cannot be elevated for system billing operations."
        )
    return trusted


AGREEMENT_OWNED_EVENT_TYPES: frozenset[str] = frozenset({
    "subscription.authenticated",
    "subscription.activated",
    "subscription.updated",
    "subscription.completed",
})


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
        "deferred_unassociated_reconciliation",
        "unsupported_ignored",
    ]
    razorpay_event: str
    event_id: str
    webhook_staged: bool = False
    webhook_duplicate: bool = False
    registration: EventRegistrationResult | None = None
    dispute_id: uuid.UUID | None = None
    detail: str = ""


def _parse_utc_epoch(raw_ts: Any) -> datetime:
    if isinstance(raw_ts, bool) or not isinstance(raw_ts, int) or raw_ts <= 0:
        raise RazorpayBridgeValidationError("Webhook created_at must be a positive Unix timestamp.")
    return datetime.fromtimestamp(raw_ts, tz=timezone.utc)


def _compact_idem_key(event_id: str) -> str:
    """Produce a bounded <=96-char idempotency key preserving exact identity or SHA-256."""
    direct = f"rzp:{event_id}"
    if len(direct) <= 96:
        return direct
    digest = hashlib.sha256(event_id.encode("utf-8")).hexdigest()
    return f"rzp_sha256:{digest}"


def _extract_payment_entity(payload: dict[str, Any]) -> dict[str, Any]:
    payment = ((payload.get("payload") or {}).get("payment") or {}).get("entity")
    if not isinstance(payment, dict):
        raise RazorpayBridgeValidationError("Missing payment entity in Razorpay webhook payload.")
    return payment


def _extract_provider_subscription_id(payload: dict[str, Any]) -> str | None:
    inner = payload.get("payload") or {}
    sub_ent = (inner.get("subscription") or {}).get("entity")
    if isinstance(sub_ent, dict) and sub_ent.get("id"):
        return str(sub_ent["id"]).strip()
    pay_ent = (inner.get("payment") or {}).get("entity")
    if isinstance(pay_ent, dict) and pay_ent.get("subscription_id"):
        return str(pay_ent["subscription_id"]).strip()
    inv_ent = (inner.get("invoice") or {}).get("entity")
    if isinstance(inv_ent, dict) and inv_ent.get("subscription_id"):
        return str(inv_ent["subscription_id"]).strip()
    return None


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


async def _resolve_provenance(
    db: AsyncSession,
    *,
    envelope: dict[str, Any],
    organization_id: uuid.UUID | None,
    subscription_id: uuid.UUID | None,
    billing_period_id: uuid.UUID | None,
) -> tuple[Subscription, OrganizationBillingPeriod]:
    """Resolve Subscription & OrganizationBillingPeriod from persisted DB records.

    When the signed payload carries a Razorpay `provider_subscription_id`, resolve
    strictly against that persisted mapping and reject any mismatch with optional
    caller-supplied hints.
    """
    provider_sub_id = _extract_provider_subscription_id(envelope)
    if provider_sub_id:
        matches = (
            await db.execute(
                select(Subscription).where(
                    Subscription.provider == "razorpay",
                    Subscription.environment == "test",
                    Subscription.provider_subscription_id == provider_sub_id,
                )
            )
        ).scalars().all()
        if len(matches) == 0:
            raise RazorpayBridgeTenantError(
                f"No persisted test-mode subscription matches provider_subscription_id '{provider_sub_id}'."
            )
        if len(matches) > 1:
            raise RazorpayBridgeTenantError(
                f"Ambiguous persisted subscriptions for provider_subscription_id '{provider_sub_id}'."
            )
        sub = matches[0]
        if organization_id is not None and sub.organization_id != organization_id:
            raise RazorpayBridgeTenantError("Caller organization_id does not match persisted subscription owner.")
        if subscription_id is not None and sub.id != subscription_id:
            raise RazorpayBridgeTenantError("Caller subscription_id does not match resolved subscription.")
    else:
        # Stage F.6.4.2: NEVER trust caller-supplied organization/subscription IDs as proof of ownership.
        raise RazorpayBridgeTenantError(
            "Missing authoritative provider_subscription_id in signed payload; failing closed."
        )

    sub_env = (getattr(sub, "environment", "") or "").strip().lower()
    if sub_env != "test":
        raise RazorpayBridgeEnvironmentError(
            f"Refusing non-test subscription environment '{sub_env}' in test-mode bridge."
        )

    if billing_period_id is not None:
        period = (
            await db.execute(
                select(OrganizationBillingPeriod).where(
                    OrganizationBillingPeriod.id == billing_period_id,
                    OrganizationBillingPeriod.organization_id == sub.organization_id,
                )
            )
        ).scalar_one_or_none()
    else:
        period = (
            await db.execute(
                select(OrganizationBillingPeriod).where(
                    OrganizationBillingPeriod.organization_id == sub.organization_id,
                    OrganizationBillingPeriod.is_active == True,
                )
            )
        ).scalar_one_or_none()

    if period is None or period.organization_id != sub.organization_id:
        raise RazorpayBridgeTenantError("Billing period not found for resolved organization.")
    if period.subscription_id is not None and period.subscription_id != sub.id:
        raise RazorpayBridgeTenantError("Billing period does not belong to resolved subscription.")
    return sub, period


def _map_registration_action(reg: EventRegistrationResult) -> Literal["enqueued", "replayed", "conflict"]:
    if reg.outcome.value == "registered":
        return "enqueued"
    if reg.outcome.value == "conflict":
        return "conflict"
    return "replayed"


async def bridge_staged_razorpay_event(
    db: AsyncSession,
    *,
    claimed_event: ClaimedWebhookEvent | BillingWebhookEvent,
    actor_user_id: uuid.UUID,
    sku_catalog: TestModeSkuCatalog,
    webhook_duplicate: bool = False,
    organization_id: uuid.UUID | None = None,
    subscription_id: uuid.UUID | None = None,
    billing_period_id: uuid.UUID | None = None,
    previous_billing_period_id: uuid.UUID | None = None,
    sku_code: str | None = None,
    commit: bool = False,
    _resolved_provenance: tuple[Subscription, OrganizationBillingPeriod] | None = None,
) -> BridgeResult:
    """Bridge an already signature-verified, durably staged Razorpay test-mode event.

    Trust boundary:
    - Consumes a persisted `ClaimedWebhookEvent` / `BillingWebhookEvent` whose HMAC
      signature was verified on exact raw bytes at HTTP ingress and recorded with
      `signature_verified=True`.
    - Never re-verifies re-serialized JSON as though it were raw signed bytes.
    - When lease ownership metadata is present, validates the active worker lease
      under lock via `assert_valid_worker_lease(...)` before mutating domain state.
    - When `commit=False` (worker savepoint path), flushes without committing so
      `execute_claimed_razorpay_webhook_event(...)` commits domain writes and
      event completion atomically in a single transaction.
    """
    provider = (getattr(claimed_event, "provider", "") or "").strip().lower()
    if provider != "razorpay":
        raise RazorpayBridgeValidationError(
            f"Unsupported webhook provider '{provider}'; expected 'razorpay'."
        )

    if not getattr(claimed_event, "signature_verified", False):
        raise RazorpayBridgeValidationError(
            "Refusing unverified staged webhook event (signature_verified is not True)."
        )

    clean_env = (getattr(claimed_event, "environment", "") or "").strip().lower()
    if clean_env != "test":
        raise RazorpayBridgeEnvironmentError(
            f"Stage F.6.4 bridge is strictly test-mode only (got '{clean_env}')."
        )

    event_row_id = getattr(claimed_event, "event_id", getattr(claimed_event, "id", None))
    lease_token = getattr(claimed_event, "lease_token", None)
    locked_by = getattr(claimed_event, "locked_by", None)
    if event_row_id is not None and lease_token is not None and locked_by:
        await assert_valid_worker_lease(
            db=db,
            event_id=event_row_id,
            expected_lease_token=lease_token,
            expected_worker_id=locked_by,
        )

    envelope = getattr(claimed_event, "payload", None)
    if not isinstance(envelope, dict) or envelope.get("entity") != "event":
        raise RazorpayBridgeValidationError(
            "Staged webhook payload must be a valid Razorpay event envelope object."
        )

    event_name = str(
        getattr(claimed_event, "event_type", None) or envelope.get("event") or ""
    ).strip().lower()
    rzp_event_id = str(getattr(claimed_event, "provider_event_id", "") or "").strip()
    if not rzp_event_id:
        raise RazorpayBridgeValidationError("Staged webhook missing provider_event_id.")
    effective_at = _parse_utc_epoch(envelope.get("created_at"))

    # 0. Verify authoritative persisted system billing principal for ALL bridge events
    #    (including refunds) before any staging decision or lifecycle mutation.
    await verify_trusted_bridge_actor(
        db,
        actor_user_id,
        expected_environment="test",
        expected_role="razorpay_test_bridge_worker",
    )

    # 1. Refunds: NEVER auto-approve or auto-apply. Resolve payment provenance only.
    if event_name in ("refund.created", "refund.processed", "refund.failed"):
        refund_ent = ((envelope.get("payload") or {}).get("refund") or {}).get("entity") or {}
        payment_ent = ((envelope.get("payload") or {}).get("payment") or {}).get("entity") or {}
        ref_payment_id = str(refund_ent.get("payment_id") or payment_ent.get("id") or "").strip()
        resolved_payment = None
        if ref_payment_id:
            resolved_payment = (
                await db.execute(
                    select(BillingPayment).where(
                        BillingPayment.provider == "razorpay",
                        BillingPayment.environment == "test",
                        BillingPayment.provider_payment_id == ref_payment_id,
                    )
                )
            ).scalar_one_or_none()
        if webhook_duplicate:
            return BridgeResult(
                action="replayed",
                razorpay_event=event_name,
                event_id=rzp_event_id,
                webhook_staged=True,
                webhook_duplicate=True,
                detail="Duplicate refund webhook delivery; already staged for support review.",
            )
        if resolved_payment is None:
            return BridgeResult(
                action="deferred_unassociated_reconciliation",
                razorpay_event=event_name,
                event_id=rzp_event_id,
                webhook_staged=True,
                webhook_duplicate=False,
                detail="Refund staged as unassociated event pending payment reconciliation; no entitlement changed.",
            )
        return BridgeResult(
            action="deferred_requires_support_approval",
            razorpay_event=event_name,
            event_id=rzp_event_id,
            webhook_staged=True,
            webhook_duplicate=False,
            detail="Verified refund event durably staged with resolved payment provenance; support approval required.",
        )

    # 2. Resolve authoritative persisted test-mode subscription & billing period.
    if _resolved_provenance is not None:
        sub, period = _resolved_provenance
    else:
        sub, period = await _resolve_provenance(
            db,
            envelope=envelope,
            organization_id=organization_id,
            subscription_id=subscription_id,
            billing_period_id=billing_period_id,
        )

    # 3. Disputes / chargebacks -> authoritative dispute lifecycle.
    if event_name == "payment.dispute.created":
        dispute_entity = ((envelope.get("payload") or {}).get("dispute") or {}).get("entity") or {}
        dispute_ref = str(dispute_entity.get("id") or rzp_event_id).strip()
        dispute = await open_payment_dispute(
            db,
            organization_id=sub.organization_id,
            subscription_id=sub.id,
            provider="razorpay",
            provider_dispute_id=dispute_ref,
            environment="test",
            reason=str(dispute_entity.get("reason_code") or "razorpay_dispute_created")[:128],
            idempotency_key=f"rzp_dispute:{dispute_ref}",
            commit=commit,
        )
        return BridgeResult(
            action="dispute_opened" if not webhook_duplicate else "replayed",
            razorpay_event=event_name,
            event_id=rzp_event_id,
            webhook_staged=True,
            webhook_duplicate=webhook_duplicate,
            dispute_id=dispute.id,
        )

    if event_name in ("payment.dispute.won", "payment.dispute.lost"):
        dispute_entity = ((envelope.get("payload") or {}).get("dispute") or {}).get("entity") or {}
        dispute_ref = str(dispute_entity.get("id") or "").strip()
        if not dispute_ref:
            raise RazorpayBridgeValidationError("Dispute resolution missing external dispute id.")
        existing_disp = (
            await db.execute(
                select(BillingDispute).where(
                    BillingDispute.provider == "razorpay",
                    BillingDispute.environment == "test",
                    BillingDispute.provider_dispute_id == dispute_ref,
                    BillingDispute.organization_id == sub.organization_id,
                )
            )
        ).scalar_one_or_none()
        if existing_disp is None:
            raise RazorpayBridgeTenantError(
                f"No persisted dispute found for external dispute id '{dispute_ref}'."
            )
        outcome: Literal["won", "lost"] = "won" if event_name.endswith(".won") else "lost"
        if existing_disp.status != "open":
            if existing_disp.status != outcome:
                return BridgeResult(
                    action="conflict",
                    razorpay_event=event_name,
                    event_id=rzp_event_id,
                    webhook_staged=True,
                    webhook_duplicate=webhook_duplicate,
                    dispute_id=existing_disp.id,
                    detail=f"Dispute already terminally resolved as '{existing_disp.status}'.",
                )
            return BridgeResult(
                action="replayed",
                razorpay_event=event_name,
                event_id=rzp_event_id,
                webhook_staged=True,
                webhook_duplicate=webhook_duplicate,
                dispute_id=existing_disp.id,
            )
        resolved = await resolve_payment_dispute(
            db,
            organization_id=sub.organization_id,
            dispute_id=existing_disp.id,
            outcome=outcome,
            commit=commit,
        )
        return BridgeResult(
            action="dispute_resolved",
            razorpay_event=event_name,
            event_id=rzp_event_id,
            webhook_staged=True,
            webhook_duplicate=webhook_duplicate,
            dispute_id=resolved.id,
        )

    # 4. Map approved subscription & add-on events to InternalBillingEvent.
    idem_key = _compact_idem_key(rzp_event_id)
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
            organization_id=sub.organization_id,
            subscription_id=sub.id,
            billing_period_id=period.id,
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
                organization_id=sub.organization_id,
                subscription_id=sub.id,
                billing_period_id=period.id,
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
                organization_id=sub.organization_id,
                subscription_id=sub.id,
                billing_period_id=period.id,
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
            organization_id=sub.organization_id,
            subscription_id=sub.id,
            billing_period_id=period.id,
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
            webhook_staged=True,
            webhook_duplicate=webhook_duplicate,
            detail=f"Razorpay event '{event_name}' is not mapped in Stage F.6.4 test-mode bridge.",
        )

    reg = await register_internal_billing_event(
        db,
        event=internal_event,
        source=BRIDGE_SOURCE_NAME,
        now=effective_at,
        commit=commit,
    )
    return BridgeResult(
        action=_map_registration_action(reg),
        razorpay_event=event_name,
        event_id=rzp_event_id,
        webhook_staged=True,
        webhook_duplicate=webhook_duplicate,
        registration=reg,
    )


async def bridge_verified_razorpay_webhook(
    db: AsyncSession,
    *,
    raw_payload: bytes,
    sig_header: str | None,
    environment: str,
    actor_user_id: uuid.UUID,
    sku_catalog: TestModeSkuCatalog,
    event_id_header: str | None = None,
    organization_id: uuid.UUID | None = None,
    subscription_id: uuid.UUID | None = None,
    billing_period_id: uuid.UUID | None = None,
    previous_billing_period_id: uuid.UUID | None = None,
    sku_code: str | None = None,
) -> BridgeResult:
    """Verify, durably stage, and bridge a Razorpay test-mode webhook event."""
    clean_env = (environment or "").strip().lower()
    if clean_env != "test":
        raise RazorpayBridgeEnvironmentError(
            f"Stage F.6.4 bridge is strictly test-mode only (got '{environment}')."
        )

    # 1. Verify HMAC-SHA256 webhook signature on exact raw bytes FIRST.
    verify_razorpay_webhook_signature(raw_payload, sig_header)

    # 2. Parse & validate Razorpay envelope using existing ingress contract.
    envelope = parse_and_validate_razorpay_envelope(raw_payload)
    event_name = str(envelope.get("event") or "").strip().lower()
    merchant_account_id = (
        str(envelope.get("account_id") or "").strip()
        or settings.razorpay_merchant_account_id
    )
    rzp_event_id = extract_razorpay_event_id(raw_payload, envelope, event_id_header)

    # 3. Validate non-refund provenance & payload contract before staging?
    #    For refunds and supported events, stage first to preserve audit evidence & conflict detection.
    supported_events = {
        "refund.created",
        "refund.processed",
        "refund.failed",
        "payment.dispute.created",
        "payment.dispute.won",
        "payment.dispute.lost",
        "subscription.activated",
        "subscription.charged",
        "order.paid",
        "payment.failed",
        "subscription.cancelled",
        "subscription.completed",
        "subscription.resumed",
    }
    if event_name not in supported_events:
        # Preserve existing provenance failure check for unmapped events with no persisted sub.
        await _resolve_provenance(
            db,
            envelope=envelope,
            organization_id=organization_id,
            subscription_id=subscription_id,
            billing_period_id=billing_period_id,
        )
        return BridgeResult(
            action="unsupported_ignored",
            razorpay_event=event_name,
            event_id=rzp_event_id,
            detail=f"Razorpay event '{event_name}' is not mapped in Stage F.6.4 test-mode bridge.",
        )

    resolved_prov: tuple[Subscription, OrganizationBillingPeriod] | None = None
    # Pre-validate provenance & payment contract for non-refund events before committing staging row
    # so existing direct-call tests that expect validation/tenant errors raise cleanly.
    if event_name not in ("refund.created", "refund.processed", "refund.failed"):
        sub, period = await _resolve_provenance(
            db,
            envelope=envelope,
            organization_id=organization_id,
            subscription_id=subscription_id,
            billing_period_id=billing_period_id,
        )
        resolved_prov = (sub, period)
        if event_name in ("subscription.activated", "subscription.charged"):
            payment = _extract_payment_entity(envelope)
            sub_entity = ((envelope.get("payload") or {}).get("subscription") or {}).get("entity") or {}
            plan_id = str(sub_entity.get("plan_id") or sub.provider_plan_id or "").strip()
            plan_sku = sku_catalog.plans.get(plan_id)
            if plan_sku is None:
                raise RazorpayBridgeValidationError(
                    f"Unconfigured test-mode plan_id '{plan_id}'; failing closed."
                )
            _verify_captured_payment(
                payment,
                expected_amount=plan_sku.expected_amount_minor_units,
                expected_currency=plan_sku.expected_currency,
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
            _verify_captured_payment(
                payment,
                expected_amount=addon.expected_amount_minor_units,
                expected_currency=addon.expected_currency,
            )

    try:
        staged_event, is_new = await ingest_razorpay_webhook_event(
            db,
            event_id=rzp_event_id,
            event_type=event_name,
            payload=envelope,
            merchant_account_id=merchant_account_id,
            environment="test",
        )
    except RazorpayWebhookPayloadConflictError as exc:
        return BridgeResult(
            action="conflict",
            razorpay_event=event_name,
            event_id=rzp_event_id,
            webhook_staged=True,
            detail=str(exc),
        )

    return await bridge_staged_razorpay_event(
        db,
        claimed_event=staged_event,
        actor_user_id=actor_user_id,
        sku_catalog=sku_catalog,
        webhook_duplicate=not is_new,
        organization_id=organization_id,
        subscription_id=subscription_id,
        billing_period_id=billing_period_id,
        previous_billing_period_id=previous_billing_period_id,
        sku_code=sku_code,
        commit=True,
        _resolved_provenance=resolved_prov,
    )


def create_razorpay_bridge_worker_handler(
    *,
    sku_catalog: TestModeSkuCatalog,
    actor_user_id: uuid.UUID,
) -> RazorpayWebhookHandler:
    """Create a leased-worker handler invoking `bridge_staged_razorpay_event` atomically.

    Parameter 0 is intentionally named `claimed` so `execute_claimed_razorpay_webhook_event`
    passes the full `ClaimedWebhookEvent` (preserving `signature_verified`, `environment`,
    `merchant_account_id`, `provider_event_id`, and lease fencing metadata).
    """

    async def _handle_bridge_event(claimed: ClaimedWebhookEvent, db: AsyncSession) -> None:
        try:
            result = await bridge_staged_razorpay_event(
                db,
                claimed_event=claimed,
                actor_user_id=actor_user_id,
                sku_catalog=sku_catalog,
                commit=False,
            )
        except RazorpayBridgeEnvironmentError as exc:
            raise RazorpayScopeMismatchError(str(exc)) from exc
        except RazorpayBridgeActorAuthorizationError as exc:
            raise RazorpayScopeMismatchError(str(exc)) from exc
        except RazorpayBridgeValidationError as exc:
            raise RazorpayPayloadValidationError(str(exc)) from exc
        except RazorpayBridgeTenantError as exc:
            raise RazorpayWebhookReconciliationConflictError(
                str(exc),
                case_key=f"rzp_bridge_tenant:{claimed.provider_event_id}"[:255],
                reason="bridge_tenant_provenance_failed",
                raw_event_id=claimed.event_id,
                diagnostic_payload={
                    "provider_event_id": claimed.provider_event_id,
                    "event_type": claimed.event_type,
                    "environment": claimed.environment,
                },
            ) from exc

        if result.action == "conflict":
            raise RazorpayWebhookReconciliationConflictError(
                result.detail or f"Bridge conflict on event '{claimed.provider_event_id}'.",
                case_key=f"rzp_bridge_conflict:{claimed.provider_event_id}"[:255],
                reason="bridge_conflict",
                raw_event_id=claimed.event_id,
                diagnostic_payload={
                    "provider_event_id": claimed.provider_event_id,
                    "event_type": claimed.event_type,
                    "dispute_id": str(result.dispute_id) if result.dispute_id else None,
                    "detail": result.detail,
                },
            )
        if result.action == "unsupported_ignored":
            raise RazorpayUnknownEventError(
                result.detail or f"Unsupported bridge event '{claimed.event_type}'."
            )

    _handle_bridge_event._is_razorpay_test_bridge_handler = True  # type: ignore[attr-defined]
    return _handle_bridge_event  # type: ignore[return-value]


def resolve_bridge_system_actor_id(raw_actor_id: str | None) -> uuid.UUID:
    """Parse and validate an explicit non-nil trusted system actor UUID from config.

    Never invents a UUID and never accepts empty, malformed, or nil identifiers.
    """
    clean = (raw_actor_id or "").strip() if isinstance(raw_actor_id, str) else ""
    if not clean:
        raise RazorpayBridgeConfigurationError(
            "RAZORPAY_TEST_BRIDGE_SYSTEM_ACTOR_ID must be explicitly configured when test bridge is enabled."
        )
    try:
        parsed = uuid.UUID(clean)
    except (ValueError, TypeError, AttributeError) as exc:
        raise RazorpayBridgeConfigurationError(
            "RAZORPAY_TEST_BRIDGE_SYSTEM_ACTOR_ID must be a valid UUID string."
        ) from exc
    if parsed == uuid.UUID(int=0):
        raise RazorpayBridgeConfigurationError(
            "RAZORPAY_TEST_BRIDGE_SYSTEM_ACTOR_ID must not be the nil UUID."
        )
    return parsed


def load_test_mode_sku_catalog_from_json(raw_json: str | None) -> TestModeSkuCatalog:
    """Parse and strictly validate a test-only SKU catalog from JSON configuration.

    Zero hardcoded production prices, currencies, top-up amounts, or session-pack sizes.
    Fails closed on empty, malformed, or inconsistent catalog definitions.
    """
    clean = (raw_json or "").strip() if isinstance(raw_json, str) else ""
    if not clean:
        raise RazorpayBridgeConfigurationError(
            "RAZORPAY_TEST_BRIDGE_SKU_CATALOG_JSON must be configured when test bridge is enabled."
        )
    try:
        data = json.loads(clean)
    except (ValueError, TypeError) as exc:
        raise RazorpayBridgeConfigurationError(
            "RAZORPAY_TEST_BRIDGE_SKU_CATALOG_JSON is not valid JSON."
        ) from exc
    if not isinstance(data, dict):
        raise RazorpayBridgeConfigurationError(
            "RAZORPAY_TEST_BRIDGE_SKU_CATALOG_JSON must be a JSON object."
        )

    raw_plans = data.get("plans") or {}
    raw_addons = data.get("addons") or {}
    if not isinstance(raw_plans, dict) or not isinstance(raw_addons, dict):
        raise RazorpayBridgeConfigurationError(
            "SKU catalog 'plans' and 'addons' must be JSON objects."
        )

    plans: dict[str, TestModePlanSku] = {}
    for key, entry in raw_plans.items():
        if not isinstance(entry, dict):
            raise RazorpayBridgeConfigurationError(f"Plan entry '{key}' must be a JSON object.")
        plan_id = str(entry.get("provider_plan_id") or "").strip()
        if not plan_id or plan_id != str(key).strip():
            raise RazorpayBridgeConfigurationError(
                f"Plan entry key '{key}' must match non-empty 'provider_plan_id'."
            )
        tier = str(entry.get("plan_tier") or "").strip().lower()
        if tier not in ("starter", "growth", "agency"):
            raise RazorpayBridgeConfigurationError(
                f"Plan '{plan_id}' has invalid plan_tier '{tier}'."
            )
        amount = entry.get("expected_amount_minor_units")
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            raise RazorpayBridgeConfigurationError(
                f"Plan '{plan_id}' expected_amount_minor_units must be a positive integer."
            )
        currency = _validate_test_catalog_currency(
            entry.get("expected_currency"), f"Plan '{plan_id}'"
        )
        plans[plan_id] = TestModePlanSku(
            provider_plan_id=plan_id,
            plan_tier=tier,  # type: ignore[arg-type]
            expected_amount_minor_units=amount,
            expected_currency=currency,
        )

    addons: dict[str, TestModeAddOnSku] = {}
    for key, entry in raw_addons.items():
        if not isinstance(entry, dict):
            raise RazorpayBridgeConfigurationError(f"Addon entry '{key}' must be a JSON object.")
        sku_code = str(entry.get("sku_code") or "").strip()
        if not sku_code or sku_code != str(key).strip():
            raise RazorpayBridgeConfigurationError(
                f"Addon entry key '{key}' must match non-empty 'sku_code'."
            )
        sku_type = str(entry.get("sku_type") or "").strip().lower()
        if sku_type not in ("credit_top_up", "session_pack"):
            raise RazorpayBridgeConfigurationError(
                f"Addon '{sku_code}' has invalid sku_type '{sku_type}'."
            )
        amount = entry.get("expected_amount_minor_units")
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            raise RazorpayBridgeConfigurationError(
                f"Addon '{sku_code}' expected_amount_minor_units must be a positive integer."
            )
        currency = _validate_test_catalog_currency(
            entry.get("expected_currency"), f"Addon '{sku_code}'"
        )
        top_up_micros: int | None = None
        pack_qty: int | None = None
        if sku_type == "credit_top_up":
            raw_credits = entry.get("top_up_micro_credits")
            if isinstance(raw_credits, bool) or not isinstance(raw_credits, int) or raw_credits <= 0:
                raise RazorpayBridgeConfigurationError(
                    f"Addon '{sku_code}' top_up_micro_credits must be a positive integer."
                )
            top_up_micros = raw_credits
        else:
            raw_qty = entry.get("session_pack_quantity")
            if isinstance(raw_qty, bool) or not isinstance(raw_qty, int) or raw_qty <= 0:
                raise RazorpayBridgeConfigurationError(
                    f"Addon '{sku_code}' session_pack_quantity must be a positive integer."
                )
            pack_qty = raw_qty
        addons[sku_code] = TestModeAddOnSku(
            sku_code=sku_code,
            sku_type=sku_type,  # type: ignore[arg-type]
            expected_amount_minor_units=amount,
            expected_currency=currency,
            top_up_micro_credits=top_up_micros,
            session_pack_quantity=pack_qty,
        )

    if not plans and not addons:
        raise RazorpayBridgeConfigurationError(
            "RAZORPAY_TEST_BRIDGE_SKU_CATALOG_JSON must define at least one plan or addon."
        )
    return TestModeSkuCatalog(plans=plans, addons=addons)


def register_razorpay_bridge_handlers(
    dispatcher: RazorpayWebhookDispatcher | None = None,
    *,
    sku_catalog: TestModeSkuCatalog,
    actor_user_id: uuid.UUID,
    event_types: tuple[str, ...] = BRIDGE_WORKER_EVENT_TYPES,
) -> RazorpayWebhookHandler:
    """Explicitly register test-mode bridge handlers onto a RazorpayWebhookDispatcher.

    Never auto-registers with hardcoded prices or SKUs at import time, and refuses
    to overwrite the four agreement events owned by `agreement_handlers.py`.
    """
    overlap = AGREEMENT_OWNED_EVENT_TYPES.intersection(event_types)
    if overlap:
        raise RazorpayBridgeConfigurationError(
            f"Refusing to override agreement-owned event types: {sorted(overlap)}"
        )
    target = dispatcher or default_razorpay_dispatcher
    handler = create_razorpay_bridge_worker_handler(
        sku_catalog=sku_catalog,
        actor_user_id=actor_user_id,
    )
    for event_type in event_types:
        existing = target.get_handler(event_type)
        if existing is not None and not getattr(existing, "_is_razorpay_test_bridge_handler", False):
            raise RazorpayBridgeConfigurationError(
                f"Refusing to overwrite non-bridge handler already registered for '{event_type}'."
            )
        target.register(event_type, handler)
    return handler


def bootstrap_razorpay_test_bridge_handlers(
    dispatcher: RazorpayWebhookDispatcher | None = None,
    *,
    environment: str | None = None,
    settings_obj: Any | None = None,
) -> bool:
    """Centralized, fail-closed worker bootstrap for Stage F.6.4 test-mode bridge handlers.

    Returns:
        True if bridge handlers are registered (or already registered idempotently),
        False if `razorpay_test_bridge_enabled` is disabled.

    Security invariants:
    - Strictly disabled unless `razorpay_test_bridge_enabled` is True.
    - Refuses registration in production deployments or when `environment != 'test'`.
    - Requires explicit non-nil `razorpay_test_bridge_system_actor_id` UUID.
    - Requires explicit validated `razorpay_test_bridge_sku_catalog_json` (no hardcoded prices/SKUs).
    - Preserves all four `agreement_handlers.py` event types without collision.
    - Idempotent across repeated worker initializations.
    """
    cfg = settings_obj if settings_obj is not None else settings
    if not bool(getattr(cfg, "razorpay_test_bridge_enabled", False)):
        return False

    try:
        _, is_prod = validate_deployment_environment(getattr(cfg, "environment", None))
    except ValueError as exc:
        raise RazorpayBridgeEnvironmentError(str(exc)) from exc

    if is_prod:
        raise RazorpayBridgeEnvironmentError(
            "Test-mode Razorpay lifecycle bridge cannot be registered in production."
        )

    raw_env = (
        environment
        if environment is not None
        else getattr(cfg, "razorpay_environment", None)
    )
    clean_env = (raw_env or "").strip().lower() if isinstance(raw_env, str) else ""
    if clean_env != "test":
        raise RazorpayBridgeEnvironmentError(
            f"Test-mode Razorpay lifecycle bridge requires environment='test' (got '{raw_env}')."
        )

    actor_user_id = resolve_bridge_system_actor_id(
        getattr(cfg, "razorpay_test_bridge_system_actor_id", "")
    )
    raw_catalog = getattr(cfg, "razorpay_test_bridge_sku_catalog_json", "")
    raw_catalog_str = (
        raw_catalog.get_secret_value()
        if hasattr(raw_catalog, "get_secret_value")
        else str(raw_catalog or "")
    )
    sku_catalog = load_test_mode_sku_catalog_from_json(raw_catalog_str)

    target = dispatcher or default_razorpay_dispatcher
    # Idempotency check: skip re-registering if every intended event already has a bridge handler.
    if all(
        getattr(target.get_handler(ev), "_is_razorpay_test_bridge_handler", False)
        for ev in BRIDGE_WORKER_EVENT_TYPES
    ):
        return True

    register_razorpay_bridge_handlers(
        target,
        sku_catalog=sku_catalog,
        actor_user_id=actor_user_id,
        event_types=BRIDGE_WORKER_EVENT_TYPES,
    )
    return True
