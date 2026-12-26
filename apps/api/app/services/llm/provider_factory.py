"""Organization-scoped BYOK credential resolution and centralized LLM provider factory.

Design invariants:
- No global mutable organization-specific provider state or plaintext credential cache.
- Credentials are fetched strictly scoped to `(organization_id, provider, status='active',
  last_validated_at IS NOT NULL)` and decrypted only at invocation time using AES-256-GCM
  envelope encryption with AAD bound to `(format_version, organization_id, provider)`.
- Paid BYOK organizations never fall back to Groq or global `settings.llm_provider`.
- Free-trial organizations resolve Groq only via `resolve_provider_for_entitlement`.
- All errors are sanitized; plaintext secrets never appear in logs, repr(), or exceptions.
"""

from __future__ import annotations

import uuid

import httpx
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ai_provider_key import OrganizationAIProviderKey
from app.security.byok_encryption import (
    BYOKEncryptionError,
    KeyEncryptionKeyProvider,
    decrypt_byok_secret,
)
from app.services.llm.anthropic import AnthropicProvider
from app.services.llm.base import BaseLLMProvider, LLMConfigurationError
from app.services.llm.entitlements import (
    BYOKProviderConfig,
    InferenceEntitlementMode,
    ManagedGeminiConfig,
    OrganizationEntitlement,
    SUPPORTED_BYOK_PROVIDERS,
    resolve_provider_for_entitlement,
)
from app.services.llm.gemini import GeminiProvider
from app.services.llm.openai import OpenAIProvider


class BYOKCredentialResolutionError(LLMConfigurationError):
    """Sanitized failure raised when an org's BYOK credential cannot be resolved or used."""


def _normalize_byok_provider(provider: str) -> str:
    norm = (provider or "").strip().lower()
    if norm not in SUPPORTED_BYOK_PROVIDERS:
        raise LLMConfigurationError(
            f"Unsupported BYOK provider '{norm}'. Supported providers: {sorted(SUPPORTED_BYOK_PROVIDERS)}."
        )
    return norm


def build_byok_provider(
    provider_name: str,
    *,
    api_key: SecretStr,
    model_name: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> BaseLLMProvider:
    """Instantiate the authorized BYOK adapter for a paid organization.

    Never returns GroqProvider or MockLLMProvider and never caches credentials globally.
    """
    norm_provider = _normalize_byok_provider(provider_name)
    raw_key = api_key.get_secret_value().strip() if isinstance(api_key, SecretStr) else ""
    if not raw_key:
        raise BYOKCredentialResolutionError(
            f"BYOK API key for provider '{norm_provider}' is missing or empty."
        )
    clean_model = (model_name or "").strip()
    if not clean_model:
        raise LLMConfigurationError(
            f"Model name for BYOK provider '{norm_provider}' must be non-empty."
        )

    if norm_provider == "openai":
        return OpenAIProvider(api_key=raw_key, model_name=clean_model, transport=transport)
    if norm_provider == "gemini":
        return GeminiProvider(api_key=raw_key, model_name=clean_model, transport=transport)
    if norm_provider == "claude":
        return AnthropicProvider(api_key=raw_key, model_name=clean_model, transport=transport)

    raise LLMConfigurationError(f"Unsupported BYOK provider '{norm_provider}'.")


def build_managed_gemini_provider(
    *,
    api_key: SecretStr,
    model_name: str,
    thinking_level: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> GeminiProvider:
    """Instantiate a managed Gemini adapter using Aptlyst-owned credentials.

    Strictly isolated from customer BYOK credential lookup (`load_active_validated_byok_credential`).
    Never caches credentials globally and never falls back to a customer key or Groq.
    """
    raw_key = api_key.get_secret_value().strip() if isinstance(api_key, SecretStr) else ""
    if not raw_key:
        raise LLMConfigurationError("Managed Gemini API key must be non-empty.")
    clean_model = (model_name or "").strip()
    if not clean_model:
        raise LLMConfigurationError("Managed Gemini model_name must be non-empty.")
    return GeminiProvider(
        api_key=raw_key,
        model_name=clean_model,
        thinking_level=thinking_level,
        transport=transport,
    )


async def load_active_validated_byok_credential(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    kek_provider: KeyEncryptionKeyProvider | None = None,
) -> SecretStr:
    """Load and decrypt an organization's active, validated BYOK API key at invocation time.

    Fails closed on:
    - Invalid organization_id or unsupported provider.
    - Missing, revoked, or unvalidated (`last_validated_at IS NULL`) credentials.
    - Organization/provider ownership mismatch (defense-in-depth).
    - Decryption or AAD authentication failure.
    """
    if not isinstance(organization_id, uuid.UUID):
        raise BYOKCredentialResolutionError("Valid organization_id is required for credential resolution.")

    norm_provider = _normalize_byok_provider(provider)

    stmt = select(OrganizationAIProviderKey).where(
        OrganizationAIProviderKey.organization_id == organization_id,
        OrganizationAIProviderKey.provider == norm_provider,
        OrganizationAIProviderKey.status == "active",
        OrganizationAIProviderKey.last_validated_at.is_not(None),
    )
    record = (await db.execute(stmt)).scalar_one_or_none()
    if record is None:
        raise BYOKCredentialResolutionError(
            f"No active validated BYOK credential found for provider '{norm_provider}'."
        )

    # Defense-in-depth ownership and lifecycle checks
    if record.organization_id != organization_id:
        raise BYOKCredentialResolutionError(
            "Resolved BYOK credential does not belong to the authorized organization."
        )
    if (record.provider or "").strip().lower() != norm_provider:
        raise BYOKCredentialResolutionError(
            "Resolved BYOK credential provider mismatch."
        )
    if record.status != "active" or record.revoked_at is not None:
        raise BYOKCredentialResolutionError(
            f"BYOK credential for provider '{norm_provider}' is revoked or inactive."
        )
    if record.last_validated_at is None:
        raise BYOKCredentialResolutionError(
            f"BYOK credential for provider '{norm_provider}' has not been validated."
        )

    try:
        secret = decrypt_byok_secret(
            encrypted_secret=record.encrypted_secret,
            encrypted_dek=record.encrypted_dek,
            nonce=record.nonce,
            kek_version=record.kek_version,
            organization_id=organization_id,
            provider=norm_provider,
            kek_provider=kek_provider,
        )
    except BYOKEncryptionError:
        raise BYOKCredentialResolutionError(
            f"Failed to decrypt BYOK credential for provider '{norm_provider}'."
        ) from None

    return secret


async def resolve_authorized_llm_provider(
    db: AsyncSession,
    *,
    entitlement: OrganizationEntitlement,
    model_name: str | None = None,
    expected_organization_id: uuid.UUID | None = None,
    kek_provider: KeyEncryptionKeyProvider | None = None,
    managed_gemini_api_key: SecretStr | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> BaseLLMProvider:
    """Resolve and construct the exact LLM provider authorized by `entitlement`.

    - `TRIAL_GROQ`: returns GroqProvider via `resolve_provider_for_entitlement`.
    - `PAID_BYOK`: loads and decrypts the org's active validated credential and
      constructs the matching OpenAI/Gemini/Claude adapter with no fallback to Groq.
    - `BLOCKED` or mismatched tenant: fails closed with LLMConfigurationError.
    """
    if not entitlement.is_allowed:
        raise LLMConfigurationError(
            entitlement.message or "Organization is not entitled to perform AI inference."
        )
    if entitlement.organization_id is None or not isinstance(entitlement.organization_id, uuid.UUID):
        raise BYOKCredentialResolutionError("Entitlement is missing valid organization_id.")
    if (
        expected_organization_id is not None
        and expected_organization_id != entitlement.organization_id
    ):
        raise BYOKCredentialResolutionError(
            "Entitlement organization_id does not match the authenticated organization context."
        )

    if entitlement.mode == InferenceEntitlementMode.TRIAL_GROQ:
        return resolve_provider_for_entitlement(entitlement)

    if entitlement.mode == InferenceEntitlementMode.PAID_BYOK:
        cfg = entitlement.byok_config
        if cfg is None or not cfg.has_valid_key:
            raise BYOKCredentialResolutionError(
                "Paid subscription requires an active validated BYOK provider key."
            )
        norm_provider = _normalize_byok_provider(cfg.provider_name)
        effective_model = (model_name if model_name is not None else cfg.model_name).strip()
        if not effective_model:
            raise LLMConfigurationError(
                f"Model name for BYOK provider '{norm_provider}' must be non-empty."
            )

        secret = await load_active_validated_byok_credential(
            db,
            organization_id=entitlement.organization_id,
            provider=norm_provider,
            kek_provider=kek_provider,
        )

        def _factory(resolved_cfg: BYOKProviderConfig) -> BaseLLMProvider:
            return build_byok_provider(
                resolved_cfg.provider_name,
                api_key=secret,
                model_name=effective_model,
                transport=transport,
            )

        return resolve_provider_for_entitlement(
            entitlement,
            byok_provider_factory=_factory,
        )

    if entitlement.mode == InferenceEntitlementMode.PAID_MANAGED_GEMINI:
        cfg = entitlement.managed_gemini_config
        if cfg is None or not isinstance(cfg.model_name, str) or not cfg.model_name.strip():
            raise LLMConfigurationError(
                "Paid managed Gemini inference requires explicit model configuration."
            )
        if not isinstance(managed_gemini_api_key, SecretStr) or not managed_gemini_api_key.get_secret_value().strip():
            raise LLMConfigurationError(
                "Managed Gemini API key is not configured; failing closed."
            )
        effective_model = (model_name if model_name is not None else cfg.model_name).strip()
        if not effective_model:
            raise LLMConfigurationError(
                "Managed Gemini model_name must be non-empty."
            )

        def _managed_factory(resolved_cfg: ManagedGeminiConfig) -> BaseLLMProvider:
            return build_managed_gemini_provider(
                api_key=managed_gemini_api_key,
                model_name=effective_model,
                thinking_level=resolved_cfg.thinking_level,
                transport=transport,
            )

        return resolve_provider_for_entitlement(
            entitlement,
            managed_gemini_provider_factory=_managed_factory,
        )

    raise LLMConfigurationError("Unsupported entitlement mode; failing closed.")
