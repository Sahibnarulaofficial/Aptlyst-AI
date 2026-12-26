"""Authoritative chatbot-scoped provider-config hydration & tenant-safe resolution.

Stage F.4.2 boundary:
- Loads `Chatbot` and `ChatbotProviderConfig` strictly scoped to the verified
  organization context (never trusts frontend-supplied org IDs).
- Distinguishes `TRIAL_GROQ`, `PAID_BYOK`, and `PAID_MANAGED_GEMINI` without
  fallback between modes.
- Never performs inference, never deducts credits, and never exposes plaintext
  or encrypted credential material.
"""

from __future__ import annotations

from datetime import datetime
import uuid

import httpx
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ai_provider_key import OrganizationAIProviderKey
from app.models.billing import OrganizationBillingPeriod
from app.models.chatbot import Chatbot
from app.models.runtime_config_and_sessions import (
    BYOK_PROVIDER_IDS,
    CHATBOT_BILLING_MODES,
    ChatbotProviderConfig,
)
from app.security.byok_encryption import KeyEncryptionKeyProvider
from app.services.llm.base import BaseLLMProvider, LLMConfigurationError
from app.services.llm.entitlements import (
    BYOKProviderConfig,
    ManagedGeminiConfig,
    OrganizationEntitlement,
    TrialCreditStatus,
    resolve_organization_llm_entitlement,
)
from app.services.llm.provider_factory import resolve_authorized_llm_provider


class ChatbotProviderConfigError(LLMConfigurationError):
    """Sanitized failure raised when chatbot provider configuration is missing or invalid."""


async def load_chatbot_provider_config(
    db: AsyncSession,
    *,
    chatbot_id: uuid.UUID,
    expected_tenant_org_id: uuid.UUID,
) -> ChatbotProviderConfig:
    """Load and validate the 1:1 `ChatbotProviderConfig` for an authenticated tenant."""
    if not isinstance(chatbot_id, uuid.UUID):
        raise ChatbotProviderConfigError("Valid chatbot_id is required.")
    if not isinstance(expected_tenant_org_id, uuid.UUID):
        raise ChatbotProviderConfigError("Valid expected_tenant_org_id is required.")

    bot = (
        await db.execute(
            select(Chatbot).where(
                Chatbot.id == chatbot_id,
                Chatbot.organization_id == expected_tenant_org_id,
            )
        )
    ).scalar_one_or_none()
    if bot is None or bot.organization_id != expected_tenant_org_id:
        raise ChatbotProviderConfigError(
            "Chatbot not found for the authorized organization."
        )

    rows = (
        await db.execute(
            select(ChatbotProviderConfig).where(
                ChatbotProviderConfig.chatbot_id == chatbot_id,
                ChatbotProviderConfig.organization_id == expected_tenant_org_id,
            )
        )
    ).scalars().all()
    if len(rows) == 0:
        raise ChatbotProviderConfigError(
            "Chatbot provider configuration is missing."
        )
    if len(rows) > 1:
        raise ChatbotProviderConfigError(
            "Ambiguous duplicate chatbot provider configuration detected."
        )

    cfg = rows[0]
    if cfg.chatbot_id != chatbot_id or cfg.organization_id != expected_tenant_org_id:
        raise ChatbotProviderConfigError(
            "Chatbot provider configuration ownership mismatch."
        )

    billing_mode = (cfg.billing_mode or "").strip().lower()
    provider = (cfg.provider or "").strip().lower()
    model_name = (cfg.model_name or "").strip()

    if billing_mode not in CHATBOT_BILLING_MODES:
        raise ChatbotProviderConfigError(
            f"Unsupported chatbot billing_mode '{billing_mode}'."
        )
    if not model_name:
        raise ChatbotProviderConfigError(
            "Chatbot provider configuration model_name must be non-empty."
        )

    if billing_mode == "byok":
        if provider not in BYOK_PROVIDER_IDS:
            raise ChatbotProviderConfigError(
                f"Provider '{provider}' is not supported for BYOK billing mode."
            )
        if not isinstance(cfg.provider_key_id, uuid.UUID):
            raise ChatbotProviderConfigError(
                "BYOK chatbot configuration requires an explicit provider_key_id."
            )
    elif billing_mode == "managed":
        if cfg.provider_key_id is not None:
            raise ChatbotProviderConfigError(
                "Managed chatbot configuration must not reference a BYOK provider_key_id."
            )

    return cfg


async def _load_validated_byok_descriptor(
    db: AsyncSession,
    *,
    cfg: ChatbotProviderConfig,
    organization_id: uuid.UUID,
) -> BYOKProviderConfig:
    """Confirm the referenced BYOK credential row is active, validated, and org/provider-matched."""
    provider = (cfg.provider or "").strip().lower()
    key_row = (
        await db.execute(
            select(OrganizationAIProviderKey).where(
                OrganizationAIProviderKey.id == cfg.provider_key_id,
                OrganizationAIProviderKey.organization_id == organization_id,
                OrganizationAIProviderKey.provider == provider,
            )
        )
    ).scalar_one_or_none()
    if key_row is None:
        raise ChatbotProviderConfigError(
            f"Referenced BYOK credential not found for provider '{provider}'."
        )
    if key_row.organization_id != organization_id or (key_row.provider or "").strip().lower() != provider:
        raise ChatbotProviderConfigError(
            "Referenced BYOK credential ownership or provider mismatch."
        )
    if key_row.status != "active" or key_row.revoked_at is not None:
        raise ChatbotProviderConfigError(
            f"Referenced BYOK credential for provider '{provider}' is inactive or revoked."
        )
    if key_row.last_validated_at is None:
        raise ChatbotProviderConfigError(
            f"Referenced BYOK credential for provider '{provider}' has not been validated."
        )
    return BYOKProviderConfig(
        provider_name=provider,
        model_name=(cfg.model_name or "").strip(),
        has_valid_key=True,
    )


async def resolve_chatbot_authorized_provider(
    db: AsyncSession,
    *,
    chatbot_id: uuid.UUID,
    expected_tenant_org_id: uuid.UUID,
    billing_period: OrganizationBillingPeriod | None = None,
    trial_credit_status: TrialCreditStatus | None = None,
    managed_gemini_api_key: SecretStr | None = None,
    kek_provider: KeyEncryptionKeyProvider | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    now: datetime | None = None,
) -> tuple[OrganizationEntitlement, BaseLLMProvider]:
    """Hydrate `ChatbotProviderConfig`, enforce entitlement, and construct the authorized adapter.

    Does NOT perform inference, deduct credits, or silently fall back between providers.
    """
    cfg = await load_chatbot_provider_config(
        db,
        chatbot_id=chatbot_id,
        expected_tenant_org_id=expected_tenant_org_id,
    )

    billing_mode = cfg.billing_mode.strip().lower()
    provider_name = cfg.provider.strip().lower()
    model_name = cfg.model_name.strip()

    prefer_managed_gemini = billing_mode == "managed" and provider_name == "gemini"
    managed_cfg = ManagedGeminiConfig(model_name=model_name) if prefer_managed_gemini else None
    byok_cfg: BYOKProviderConfig | None = None

    if billing_mode == "byok":
        byok_cfg = await _load_validated_byok_descriptor(
            db,
            cfg=cfg,
            organization_id=expected_tenant_org_id,
        )

    entitlement = await resolve_organization_llm_entitlement(
        db,
        organization_id=expected_tenant_org_id,
        expected_tenant_org_id=expected_tenant_org_id,
        billing_period=billing_period,
        trial_credit_status=trial_credit_status,
        byok_config=byok_cfg,
        requested_provider=provider_name,
        prefer_managed_gemini=prefer_managed_gemini,
        managed_gemini_config=managed_cfg,
        now=now,
    )
    if not entitlement.is_allowed:
        raise LLMConfigurationError(
            entitlement.message or "Organization is not entitled to perform AI inference."
        )

    adapter = await resolve_authorized_llm_provider(
        db,
        entitlement=entitlement,
        expected_organization_id=expected_tenant_org_id,
        kek_provider=kek_provider,
        managed_gemini_api_key=managed_gemini_api_key,
        transport=transport,
    )
    return entitlement, adapter
