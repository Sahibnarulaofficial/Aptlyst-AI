"""Focused offline tests for Stage 3C.1 org-scoped provider resolution & credential integration.

Uses mocked HTTP transports, in-memory session doubles, and ephemeral random KEKs.
Zero live provider calls or production credentials.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import os
import uuid

import httpx
from pydantic import SecretStr
import pytest

from app.models.ai_provider_key import OrganizationAIProviderKey
from app.security.byok_encryption import EnvKeyringKEKProvider, encrypt_byok_secret
from app.services.llm import (
    AnthropicProvider,
    BYOKCredentialResolutionError,
    BYOKProviderConfig,
    GroqProvider,
    InferenceEntitlementMode,
    LLMConfigurationError,
    OrganizationEntitlement,
    build_byok_provider,
    load_active_validated_byok_credential,
    resolve_authorized_llm_provider,
)
from app.services.llm.gemini import GeminiProvider
from app.services.llm.openai import OpenAIProvider
from app.services.llm.entitlements import EntitlementBlockReason, SUPPORTED_BYOK_PROVIDERS


class _ScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _FakeAsyncSession:
    def __init__(self, record):
        self._record = record

    async def execute(self, stmt):
        return _ScalarResult(self._record)


def _make_kek() -> EnvKeyringKEKProvider:
    return EnvKeyringKEKProvider(active_version="v1", keyring={"v1": os.urandom(32)})


def _make_encrypted_key(
    *,
    org_id: uuid.UUID,
    provider: str,
    plaintext: str,
    kek_provider: EnvKeyringKEKProvider,
    status: str = "active",
    validated: bool = True,
    revoked_at: datetime | None = None,
) -> OrganizationAIProviderKey:
    enc = encrypt_byok_secret(
        plaintext,
        organization_id=org_id,
        provider=provider,
        kek_provider=kek_provider,
    )
    now = datetime.now(timezone.utc)
    return OrganizationAIProviderKey(
        id=uuid.uuid4(),
        organization_id=org_id,
        provider=provider,
        encrypted_secret=enc.encrypted_secret,
        encrypted_dek=enc.encrypted_dek,
        nonce=enc.nonce,
        kek_version=enc.kek_version,
        status=status,
        last_validated_at=now if validated else None,
        revoked_at=revoked_at,
    )


# =============================================================================
# 1. Provider Factory Selection Tests
# =============================================================================


@pytest.mark.parametrize(
    "provider_name,expected_cls,model_name",
    [
        ("openai", OpenAIProvider, "gpt-4o-mini"),
        ("gemini", GeminiProvider, "gemini-2.0-flash"),
        ("claude", AnthropicProvider, "claude-sonnet-4"),
    ],
)
def test_build_byok_provider_selects_correct_adapter(
    provider_name: str, expected_cls: type, model_name: str
) -> None:
    key = f"sk-test-{provider_name}-secret-12345"
    adapter = build_byok_provider(
        provider_name,
        api_key=SecretStr(key),
        model_name=model_name,
    )
    assert isinstance(adapter, expected_cls)
    assert adapter.provider_name == provider_name
    assert key not in repr(adapter)


@pytest.mark.parametrize("bad_provider", ["groq", "mock", "unknown", ""])
def test_build_byok_provider_rejects_unsupported_and_groq(bad_provider: str) -> None:
    with pytest.raises(LLMConfigurationError):
        build_byok_provider(
            bad_provider,
            api_key=SecretStr("sk-test-secret"),
            model_name="some-model",
        )


def test_build_byok_provider_rejects_empty_key_or_model() -> None:
    with pytest.raises(BYOKCredentialResolutionError):
        build_byok_provider("openai", api_key=SecretStr("   "), model_name="gpt-4o-mini")
    with pytest.raises(LLMConfigurationError):
        build_byok_provider("openai", api_key=SecretStr("sk-abc"), model_name="   ")


# =============================================================================
# 2. Secure Credential Resolution & Tenant Isolation Tests
# =============================================================================


@pytest.mark.asyncio
async def test_load_active_validated_byok_credential_roundtrip_and_no_leak() -> None:
    kek = _make_kek()
    org_id = uuid.uuid4()
    plaintext = "sk-ant-org-isolated-secret-xyz"
    rec = _make_encrypted_key(org_id=org_id, provider="claude", plaintext=plaintext, kek_provider=kek)

    secret = await load_active_validated_byok_credential(
        _FakeAsyncSession(rec),  # type: ignore[arg-type]
        organization_id=org_id,
        provider="claude",
        kek_provider=kek,
    )
    assert isinstance(secret, SecretStr)
    assert secret.get_secret_value() == plaintext
    assert plaintext not in repr(rec)


@pytest.mark.asyncio
async def test_load_credential_rejects_missing_revoked_unvalidated_and_cross_org() -> None:
    kek = _make_kek()
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    plaintext = "sk-org-a-private-key"

    # Missing
    with pytest.raises(BYOKCredentialResolutionError, match="No active validated"):
        await load_active_validated_byok_credential(
            _FakeAsyncSession(None),  # type: ignore[arg-type]
            organization_id=org_a,
            provider="openai",
            kek_provider=kek,
        )

    # Revoked
    revoked = _make_encrypted_key(
        org_id=org_a,
        provider="openai",
        plaintext=plaintext,
        kek_provider=kek,
        status="revoked",
        revoked_at=datetime.now(timezone.utc),
    )
    with pytest.raises(BYOKCredentialResolutionError, match="revoked or inactive"):
        await load_active_validated_byok_credential(
            _FakeAsyncSession(revoked),  # type: ignore[arg-type]
            organization_id=org_a,
            provider="openai",
            kek_provider=kek,
        )

    # Unvalidated
    unvalidated = _make_encrypted_key(
        org_id=org_a,
        provider="openai",
        plaintext=plaintext,
        kek_provider=kek,
        validated=False,
    )
    with pytest.raises(BYOKCredentialResolutionError, match="not been validated"):
        await load_active_validated_byok_credential(
            _FakeAsyncSession(unvalidated),  # type: ignore[arg-type]
            organization_id=org_a,
            provider="openai",
            kek_provider=kek,
        )

    # Cross-org defense-in-depth (record belongs to org_a, requested for org_b)
    with pytest.raises(BYOKCredentialResolutionError, match="does not belong"):
        await load_active_validated_byok_credential(
            _FakeAsyncSession(
                _make_encrypted_key(org_id=org_a, provider="openai", plaintext=plaintext, kek_provider=kek)
            ),  # type: ignore[arg-type]
            organization_id=org_b,
            provider="openai",
            kek_provider=kek,
        )

    # AAD / KEK mismatch fails closed with sanitized error (no secret leakage)
    wrong_kek = _make_kek()
    rec = _make_encrypted_key(org_id=org_a, provider="openai", plaintext=plaintext, kek_provider=kek)
    with pytest.raises(BYOKCredentialResolutionError, match="Failed to decrypt") as exc_info:
        await load_active_validated_byok_credential(
            _FakeAsyncSession(rec),  # type: ignore[arg-type]
            organization_id=org_a,
            provider="openai",
            kek_provider=wrong_kek,
        )
    assert plaintext not in str(exc_info.value)


# =============================================================================
# 3. Entitlement -> Authorized Provider Resolution & Concurrency Tests
# =============================================================================


@pytest.mark.asyncio
async def test_resolve_authorized_provider_paid_and_blocked_and_cross_org() -> None:
    kek = _make_kek()
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    rec = _make_encrypted_key(
        org_id=org_a,
        provider="claude",
        plaintext="sk-ant-paid-key-123",
        kek_provider=kek,
    )
    entitlement = OrganizationEntitlement(
        mode=InferenceEntitlementMode.PAID_BYOK,
        organization_id=org_a,
        permitted_providers=SUPPORTED_BYOK_PROVIDERS,
        is_paid=True,
        byok_config=BYOKProviderConfig(
            provider_name="claude",
            model_name="claude-sonnet-4",
            has_valid_key=True,
        ),
    )

    # Valid paid resolution -> AnthropicProvider
    provider = await resolve_authorized_llm_provider(
        _FakeAsyncSession(rec),  # type: ignore[arg-type]
        entitlement=entitlement,
        expected_organization_id=org_a,
        kek_provider=kek,
        transport=httpx.MockTransport(lambda r: httpx.Response(500)),
    )
    assert isinstance(provider, AnthropicProvider)
    assert provider.provider_name == "claude"
    assert provider.model_name == "claude-sonnet-4"

    # Cross-org mismatch rejected
    with pytest.raises(BYOKCredentialResolutionError, match="does not match"):
        await resolve_authorized_llm_provider(
            _FakeAsyncSession(rec),  # type: ignore[arg-type]
            entitlement=entitlement,
            expected_organization_id=org_b,
            kek_provider=kek,
        )

    # Blocked entitlement rejected
    blocked = OrganizationEntitlement(
        mode=InferenceEntitlementMode.BLOCKED,
        organization_id=org_a,
        block_reason=EntitlementBlockReason.TRIAL_CREDITS_EXHAUSTED,
        message="Trial credits exhausted.",
    )
    with pytest.raises(LLMConfigurationError, match="Trial credits exhausted"):
        await resolve_authorized_llm_provider(
            _FakeAsyncSession(None),  # type: ignore[arg-type]
            entitlement=blocked,
            kek_provider=kek,
        )


@pytest.mark.asyncio
async def test_concurrent_organizations_resolve_isolated_providers() -> None:
    kek = _make_kek()
    org_oai, org_gem, org_ant = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rec_oai = _make_encrypted_key(org_id=org_oai, provider="openai", plaintext="sk-oai-key", kek_provider=kek)
    rec_gem = _make_encrypted_key(org_id=org_gem, provider="gemini", plaintext="AIza-gem-key", kek_provider=kek)
    rec_ant = _make_encrypted_key(org_id=org_ant, provider="claude", plaintext="sk-ant-key", kek_provider=kek)

    def _ent(org_id: uuid.UUID, provider: str, model: str) -> OrganizationEntitlement:
        return OrganizationEntitlement(
            mode=InferenceEntitlementMode.PAID_BYOK,
            organization_id=org_id,
            permitted_providers=SUPPORTED_BYOK_PROVIDERS,
            is_paid=True,
            byok_config=BYOKProviderConfig(provider_name=provider, model_name=model, has_valid_key=True),
        )

    p_oai, p_gem, p_ant = await asyncio.gather(
        resolve_authorized_llm_provider(
            _FakeAsyncSession(rec_oai),  # type: ignore[arg-type]
            entitlement=_ent(org_oai, "openai", "gpt-4o-mini"),
            kek_provider=kek,
        ),
        resolve_authorized_llm_provider(
            _FakeAsyncSession(rec_gem),  # type: ignore[arg-type]
            entitlement=_ent(org_gem, "gemini", "gemini-2.0-flash"),
            kek_provider=kek,
        ),
        resolve_authorized_llm_provider(
            _FakeAsyncSession(rec_ant),  # type: ignore[arg-type]
            entitlement=_ent(org_ant, "claude", "claude-sonnet-4"),
            kek_provider=kek,
        ),
    )

    assert isinstance(p_oai, OpenAIProvider)
    assert isinstance(p_gem, GeminiProvider)
    assert isinstance(p_ant, AnthropicProvider)
    assert p_oai is not p_gem and p_gem is not p_ant


@pytest.mark.asyncio
async def test_trial_groq_only_enforcement(monkeypatch) -> None:
    from app.config import settings

    monkeypatch.setattr(settings, "groq_api_key", SecretStr("gsk-trial-test-key"))
    monkeypatch.setattr(settings, "llm_model", "openai/gpt-oss-120b")

    entitlement = OrganizationEntitlement(
        mode=InferenceEntitlementMode.TRIAL_GROQ,
        organization_id=uuid.uuid4(),
        permitted_providers=frozenset({"groq"}),
        is_trial=True,
    )
    provider = await resolve_authorized_llm_provider(
        _FakeAsyncSession(None),  # type: ignore[arg-type]
        entitlement=entitlement,
    )
    assert isinstance(provider, GroqProvider)
    assert provider.provider_name == "groq"
