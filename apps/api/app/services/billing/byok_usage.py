"""Durable, idempotent BYOK provider usage & billing-attribution service (Stage F.5.5.4E).

Rules enforced:
- Supports BYOK providers strictly: `gemini`, `openai`, `claude`.
- Always records `billing_mode='byok'` and
  `provider_cost_status='customer_billed_unknown'`.
- Never deducts or reserves Aptlyst Credits.
- Never fabricates zero usage when `usage` is missing or malformed (token
  columns remain NULL and `usage_reported=False`).
- Never fabricates dollar costs or invoice amounts.
- Never stores API keys, credentials, auth headers, prompts, or response bodies.
- Marks uncertain outcomes (`provider_failure`, `partial_stream`,
  `timeout_or_cancelled`, `usage_missing_or_malformed`, `persistence_failure`)
  with `reconciliation_required=True`.
- Idempotent per `(organization_id, request_correlation_id)` using
  `INSERT ... ON CONFLICT DO NOTHING` + re-select.
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

_PROVIDER_ALIASES: dict[str, str] = {
    "google": "gemini",
    "google_gemini": "gemini",
    "anthropic": "claude",
}

from app.models.byok_usage_record import (
    BYOK_USAGE_DELIVERY_MODES,
    BYOK_USAGE_OUTCOMES,
    BYOK_USAGE_PROVIDERS,
    ByokUsageRecord,
)
from app.models.conversation import Conversation
from app.services.llm.base import LLMUsage

BYOK_BILLING_MODE: str = "byok"
BYOK_PROVIDER_COST_STATUS: str = "customer_billed_unknown"

_RECONCILIATION_OUTCOMES: frozenset[str] = frozenset(
    {
        "provider_failure",
        "partial_stream",
        "timeout_or_cancelled",
        "usage_missing_or_malformed",
        "persistence_failure",
    }
)


class ByokUsageError(Exception):
    """Base sanitized error for BYOK usage persistence."""


class ByokUsageTenantError(ByokUsageError):
    """Raised when conversation/chatbot/organization ownership fails validation."""


class ByokUsageValidationError(ByokUsageError):
    """Raised when provider, model, delivery_mode, outcome, or correlation ID is invalid."""


def _sanitize_error_class(raw: str | None) -> str | None:
    if raw is None:
        return None
    clean = raw.strip().replace("\n", " ").replace("\r", " ")
    if not clean:
        return None
    return clean[:64]


def _extract_honest_tokens(usage: LLMUsage | None) -> tuple[bool, dict[str, int | None]]:
    """Return `(usage_reported, token_dict)` without ever fabricating zero for missing usage."""
    if not isinstance(usage, LLMUsage):
        return False, {
            "input_tokens": None,
            "output_tokens": None,
            "cached_input_tokens": None,
            "thinking_tokens": None,
            "cache_creation_5m_tokens": None,
            "cache_creation_1h_tokens": None,
        }

    def _safe_int(val: object) -> int | None:
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            return None
        return val

    inp = _safe_int(getattr(usage, "prompt_tokens", None))
    out = _safe_int(getattr(usage, "completion_tokens", None))
    cached = _safe_int(getattr(usage, "cached_prompt_tokens", None))
    thinking = _safe_int(getattr(usage, "thinking_tokens", None))
    c5m = _safe_int(getattr(usage, "cache_creation_5m_prompt_tokens", None))
    c1h = _safe_int(getattr(usage, "cache_creation_1h_prompt_tokens", None))

    reported = inp is not None and out is not None
    return reported, {
        "input_tokens": inp,
        "output_tokens": out,
        "cached_input_tokens": cached,
        "thinking_tokens": thinking,
        "cache_creation_5m_tokens": c5m,
        "cache_creation_1h_tokens": c1h,
    }


async def record_byok_usage(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    chatbot_id: uuid.UUID,
    conversation_id: uuid.UUID,
    request_correlation_id: str,
    provider: str,
    model_name: str,
    delivery_mode: str,
    outcome: str,
    usage: LLMUsage | None = None,
    provider_error_class: str | None = None,
    reconciliation_required: bool | None = None,
) -> ByokUsageRecord:
    """Persist one append-only, idempotent BYOK usage/attribution record."""
    if (
        not isinstance(organization_id, uuid.UUID)
        or not isinstance(chatbot_id, uuid.UUID)
        or not isinstance(conversation_id, uuid.UUID)
    ):
        raise ByokUsageTenantError("Valid UUID organization, chatbot, and conversation IDs are required.")

    clean_provider = (provider or "").strip().lower()
    clean_provider = _PROVIDER_ALIASES.get(clean_provider, clean_provider)
    if clean_provider not in BYOK_USAGE_PROVIDERS:
        raise ByokUsageValidationError(
            f"Unsupported BYOK provider '{clean_provider}'; expected one of {BYOK_USAGE_PROVIDERS}."
        )
    clean_model = (model_name or "").strip()
    if not clean_model or len(clean_model) > 128:
        raise ByokUsageValidationError("model_name must be 1..128 non-whitespace characters.")
    clean_req = (request_correlation_id or "").strip()
    if not clean_req or len(clean_req) > 128:
        raise ByokUsageValidationError("request_correlation_id must be 1..128 non-whitespace characters.")
    clean_delivery = (delivery_mode or "").strip().lower()
    if clean_delivery not in BYOK_USAGE_DELIVERY_MODES:
        raise ByokUsageValidationError(
            f"Unsupported delivery_mode '{clean_delivery}'; expected one of {BYOK_USAGE_DELIVERY_MODES}."
        )
    clean_outcome = (outcome or "").strip().lower()
    if clean_outcome not in BYOK_USAGE_OUTCOMES:
        raise ByokUsageValidationError(
            f"Unsupported outcome '{clean_outcome}'; expected one of {BYOK_USAGE_OUTCOMES}."
        )

    # Validate strict tenant ownership before persisting
    conv = (
        await db.execute(
            select(Conversation.id).where(
                Conversation.id == conversation_id,
                Conversation.chatbot_id == chatbot_id,
                Conversation.organization_id == organization_id,
            )
        )
    ).scalar_one_or_none()
    if conv is None:
        raise ByokUsageTenantError(
            "Conversation does not belong to the specified organization and chatbot."
        )

    usage_reported, tokens = _extract_honest_tokens(usage)
    effective_recon = (
        bool(reconciliation_required)
        if reconciliation_required is not None
        else (clean_outcome in _RECONCILIATION_OUTCOMES or (clean_outcome == "completed" and not usage_reported))
    )

    stmt = (
        pg_insert(ByokUsageRecord)
        .values(
            id=uuid.uuid4(),
            organization_id=organization_id,
            chatbot_id=chatbot_id,
            conversation_id=conversation_id,
            request_correlation_id=clean_req,
            provider=clean_provider,
            model_name=clean_model,
            billing_mode=BYOK_BILLING_MODE,
            provider_cost_status=BYOK_PROVIDER_COST_STATUS,
            delivery_mode=clean_delivery,
            outcome=clean_outcome,
            usage_reported=usage_reported,
            input_tokens=tokens["input_tokens"],
            output_tokens=tokens["output_tokens"],
            cached_input_tokens=tokens["cached_input_tokens"],
            thinking_tokens=tokens["thinking_tokens"],
            cache_creation_5m_tokens=tokens["cache_creation_5m_tokens"],
            cache_creation_1h_tokens=tokens["cache_creation_1h_tokens"],
            provider_error_class=_sanitize_error_class(provider_error_class),
            reconciliation_required=effective_recon,
        )
        .on_conflict_do_nothing(
            index_elements=["organization_id", "request_correlation_id"]
        )
    )
    await db.execute(stmt)
    await db.flush()

    row = (
        await db.execute(
            select(ByokUsageRecord).where(
                ByokUsageRecord.organization_id == organization_id,
                ByokUsageRecord.request_correlation_id == clean_req,
            )
        )
    ).scalar_one()
    return row


async def safe_record_byok_usage(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    chatbot_id: uuid.UUID,
    conversation_id: uuid.UUID,
    request_correlation_id: str,
    provider: str,
    model_name: str,
    delivery_mode: str,
    outcome: str,
    usage: LLMUsage | None = None,
    provider_error_class: str | None = None,
    reconciliation_required: bool | None = None,
) -> tuple[ByokUsageRecord | None, Exception | None]:
    """Savepoint-isolated wrapper for runtime BYOK persistence.

    Never poisons the caller's outer transaction and never pretends that
    provider execution did not occur if usage persistence fails.
    """
    try:
        async with db.begin_nested():
            rec = await record_byok_usage(
                db,
                organization_id=organization_id,
                chatbot_id=chatbot_id,
                conversation_id=conversation_id,
                request_correlation_id=request_correlation_id,
                provider=provider,
                model_name=model_name,
                delivery_mode=delivery_mode,
                outcome=outcome,
                usage=usage,
                provider_error_class=provider_error_class,
                reconciliation_required=reconciliation_required,
            )
        return rec, None
    except Exception as exc:
        logger.warning(
            "byok_usage.persist_failed org=%s req=%s delivery=%s outcome=%s error=%s",
            organization_id,
            request_correlation_id,
            delivery_mode,
            outcome,
            type(exc).__name__,
        )
        return None, exc
