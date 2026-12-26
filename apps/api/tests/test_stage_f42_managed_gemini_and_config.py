"""Offline regression tests for Stage F.4.2 managed Gemini entitlement & config hydration."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

from pydantic import SecretStr
import pytest

from app.models.ai_provider_key import OrganizationAIProviderKey
from app.models.billing import OrganizationBillingPeriod
from app.models.chatbot import Chatbot
from app.models.runtime_config_and_sessions import ChatbotProviderConfig
from app.models.subscription import Subscription, SubscriptionStatus
from app.services.llm.base import LLMConfigurationError
from app.services.llm.entitlements import (
    BYOKProviderConfig,
    EntitlementBlockReason,
    InferenceEntitlementMode,
    ManagedGeminiConfig,
    TrialCreditStatus,
    resolve_organization_llm_entitlement,
)
from app.services.llm.gemini import GeminiProvider
from app.services.llm.provider_factory import resolve_authorized_llm_provider
from app.services.llm.runtime_resolver import (
    ChatbotProviderConfigError,
    load_chatbot_provider_config,
    resolve_chatbot_authorized_provider,
)


def _now() -> datetime:
    return datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)


def _bp(org_id: uuid.UUID, tier: str = "starter", *, days: int = 30) -> OrganizationBillingPeriod:
    now = _now()
    return OrganizationBillingPeriod(
        id=uuid.uuid4(),
        organization_id=org_id,
        plan_tier=tier,
        monthly_token_quota=1_000_000,
        period_start=now - timedelta(days=1),
        period_end=now + timedelta(days=days),
        is_active=True,
        is_blocked=False,
    )


def _sub(
    org_id: uuid.UUID,
    tier: str = "starter",
    status: SubscriptionStatus = SubscriptionStatus.active,
    env: str = "test",
) -> Subscription:
    now = _now()
    return Subscription(
        id=uuid.uuid4(),
        organization_id=org_id,
        plan_tier=tier,
        status=status,
        environment=env,
        current_period_start=now - timedelta(days=1),
        current_period_end=now + timedelta(days=30),
        created_at=now - timedelta(days=1),
    )


def _mock_db_scalars(items: list):
    res = MagicMock()
    res.scalars.return_value.all.return_value = items
    res.scalar_one_or_none.return_value = items[0] if len(items) == 1 else None
    db = MagicMock()
    db.execute = AsyncMock(return_value=res)
    return db


def _seq_db(results: list[list]):
    queue = list(results)

    async def _exec(_stmt):
        items = queue.pop(0)
        res = MagicMock()
        res.scalars.return_value.all.return_value = items
        res.scalar_one_or_none.return_value = items[0] if len(items) == 1 else None
        return res

    db = MagicMock()
    db.execute = AsyncMock(side_effect=_exec)
    return db


@pytest.mark.asyncio
async def test_paid_managed_gemini_entitlement_and_isolation_from_byok() -> None:
    org_id = uuid.uuid4()
    db = _mock_db_scalars([_sub(org_id, "starter", SubscriptionStatus.active)])

    ent = await resolve_organization_llm_entitlement(
        db,
        organization_id=org_id,
        expected_tenant_org_id=org_id,
        billing_period=_bp(org_id, "starter"),
        prefer_managed_gemini=True,
        managed_gemini_config=ManagedGeminiConfig(model_name="gemini-test-model"),
        requested_provider="gemini",
        now=_now(),
    )
    assert ent.is_allowed is True
    assert ent.mode == InferenceEntitlementMode.PAID_MANAGED_GEMINI
    assert ent.is_paid is True
    assert ent.managed_gemini_config is not None
    assert ent.managed_gemini_config.model_name == "gemini-test-model"

    # Never calls BYOK credential loader!
    with patch(
        "app.services.llm.provider_factory.load_active_validated_byok_credential",
        side_effect=AssertionError("BYOK loader must never be called for managed Gemini"),
    ):
        adapter = await resolve_authorized_llm_provider(
            db,
            entitlement=ent,
            expected_organization_id=org_id,
            managed_gemini_api_key=SecretStr("managed-fake-key"),
        )
    assert isinstance(adapter, GeminiProvider)
    assert "managed-fake-key" not in repr(adapter)

    # Missing managed Gemini API key fails closed (no fallback to Groq or BYOK)
    with pytest.raises(LLMConfigurationError, match="Managed Gemini API key"):
        await resolve_authorized_llm_provider(
            db,
            entitlement=ent,
            expected_organization_id=org_id,
            managed_gemini_api_key=None,
        )


@pytest.mark.asyncio
async def test_managed_gemini_missing_config_and_wrong_provider_fail_closed() -> None:
    org_id = uuid.uuid4()
    db = _mock_db_scalars([_sub(org_id, "starter", SubscriptionStatus.active)])

    missing = await resolve_organization_llm_entitlement(
        db,
        organization_id=org_id,
        expected_tenant_org_id=org_id,
        billing_period=_bp(org_id, "starter"),
        prefer_managed_gemini=True,
        managed_gemini_config=None,
        now=_now(),
    )
    assert missing.is_allowed is False
    assert missing.block_reason == EntitlementBlockReason.MANAGED_GEMINI_NOT_CONFIGURED

    wrong_prov = await resolve_organization_llm_entitlement(
        db,
        organization_id=org_id,
        expected_tenant_org_id=org_id,
        billing_period=_bp(org_id, "starter"),
        prefer_managed_gemini=True,
        managed_gemini_config=ManagedGeminiConfig(model_name="gemini-test-model"),
        requested_provider="groq",
        now=_now(),
    )
    assert wrong_prov.is_allowed is False
    assert wrong_prov.block_reason == EntitlementBlockReason.UNSUPPORTED_PROVIDER


@pytest.mark.asyncio
async def test_trial_cannot_spoof_managed_gemini_and_inactive_sub_blocked() -> None:
    org_id = uuid.uuid4()
    # Trial org requesting gemini even with prefer_managed_gemini=True stays blocked!
    trial_db = _mock_db_scalars([_sub(org_id, "free", SubscriptionStatus.trialing)])
    trial_blocked = await resolve_organization_llm_entitlement(
        trial_db,
        organization_id=org_id,
        expected_tenant_org_id=org_id,
        billing_period=_bp(org_id, "free"),
        trial_credit_status=TrialCreditStatus.AVAILABLE,
        prefer_managed_gemini=True,
        managed_gemini_config=ManagedGeminiConfig(model_name="gemini-test-model"),
        requested_provider="gemini",
        now=_now(),
    )
    assert trial_blocked.is_allowed is False
    assert trial_blocked.block_reason == EntitlementBlockReason.UNSUPPORTED_PROVIDER

    # Inactive paid subscription fails closed
    inactive_db = _mock_db_scalars([_sub(org_id, "starter", SubscriptionStatus.canceled)])
    inactive = await resolve_organization_llm_entitlement(
        inactive_db,
        organization_id=org_id,
        expected_tenant_org_id=org_id,
        billing_period=_bp(org_id, "starter"),
        prefer_managed_gemini=True,
        managed_gemini_config=ManagedGeminiConfig(model_name="gemini-test-model"),
        now=_now(),
    )
    assert inactive.is_allowed is False
    assert inactive.block_reason == EntitlementBlockReason.SUBSCRIPTION_INACTIVE

    # Paid BYOK path unchanged
    byok_db = _mock_db_scalars([_sub(org_id, "starter", SubscriptionStatus.active)])
    byok_ent = await resolve_organization_llm_entitlement(
        byok_db,
        organization_id=org_id,
        expected_tenant_org_id=org_id,
        billing_period=_bp(org_id, "starter"),
        byok_config=BYOKProviderConfig(provider_name="openai", model_name="gpt-4o-mini", has_valid_key=True),
        now=_now(),
    )
    assert byok_ent.mode == InferenceEntitlementMode.PAID_BYOK


@pytest.mark.asyncio
async def test_load_chatbot_provider_config_isolation_and_validation() -> None:
    org_id = uuid.uuid4()
    other_org = uuid.uuid4()
    bot_id = uuid.uuid4()
    bot = Chatbot(id=bot_id, organization_id=org_id, name="Bot")
    cfg = ChatbotProviderConfig(
        id=uuid.uuid4(),
        chatbot_id=bot_id,
        organization_id=org_id,
        billing_mode="managed",
        provider="gemini",
        model_name="gemini-test-model",
        provider_key_id=None,
    )

    loaded = await load_chatbot_provider_config(
        _seq_db([[bot], [cfg]]), chatbot_id=bot_id, expected_tenant_org_id=org_id
    )
    assert loaded.id == cfg.id

    # Cross-org chatbot denied
    with pytest.raises(ChatbotProviderConfigError):
        await load_chatbot_provider_config(
            _seq_db([[]]), chatbot_id=bot_id, expected_tenant_org_id=other_org
        )

    # Missing config denied
    with pytest.raises(ChatbotProviderConfigError):
        await load_chatbot_provider_config(
            _seq_db([[bot], []]), chatbot_id=bot_id, expected_tenant_org_id=org_id
        )

    # Duplicate config denied
    with pytest.raises(ChatbotProviderConfigError):
        await load_chatbot_provider_config(
            _seq_db([[bot], [cfg, cfg]]), chatbot_id=bot_id, expected_tenant_org_id=org_id
        )

    # Managed with provider_key_id denied
    bad_managed = ChatbotProviderConfig(
        id=uuid.uuid4(),
        chatbot_id=bot_id,
        organization_id=org_id,
        billing_mode="managed",
        provider="gemini",
        model_name="gemini-test-model",
        provider_key_id=uuid.uuid4(),
    )
    with pytest.raises(ChatbotProviderConfigError):
        await load_chatbot_provider_config(
            _seq_db([[bot], [bad_managed]]), chatbot_id=bot_id, expected_tenant_org_id=org_id
        )


@pytest.mark.asyncio
async def test_resolve_chatbot_authorized_provider_byok_rejects_unvalidated_key() -> None:
    org_id = uuid.uuid4()
    bot_id = uuid.uuid4()
    key_id = uuid.uuid4()
    bot = Chatbot(id=bot_id, organization_id=org_id, name="Bot")
    cfg = ChatbotProviderConfig(
        id=uuid.uuid4(),
        chatbot_id=bot_id,
        organization_id=org_id,
        billing_mode="byok",
        provider="openai",
        model_name="gpt-4o-mini",
        provider_key_id=key_id,
    )
    unvalidated_key = OrganizationAIProviderKey(
        id=key_id,
        organization_id=org_id,
        provider="openai",
        encrypted_secret=b"enc",
        encrypted_dek=b"dek",
        nonce=b"123456789012",
        kek_version="v1",
        status="active",
        last_validated_at=None,
    )
    with pytest.raises(ChatbotProviderConfigError, match="not been validated"):
        await resolve_chatbot_authorized_provider(
            _seq_db([[bot], [cfg], [unvalidated_key]]),
            chatbot_id=bot_id,
            expected_tenant_org_id=org_id,
            billing_period=_bp(org_id, "starter"),
            now=_now(),
        )


@pytest.mark.asyncio
async def test_f421_managed_gemini_expiry_states_and_missing_subscription() -> None:
    org_id = uuid.uuid4()
    now = _now()
    m_cfg = ManagedGeminiConfig(model_name="gemini-test-model")

    # 1. Expired subscription current_period_end -> BLOCKED
    expired_sub = _sub(org_id, "starter", SubscriptionStatus.active)
    expired_sub.current_period_end = now - timedelta(seconds=1)
    r1 = await resolve_organization_llm_entitlement(
        _mock_db_scalars([expired_sub]),
        organization_id=org_id,
        expected_tenant_org_id=org_id,
        billing_period=_bp(org_id, "starter"),
        prefer_managed_gemini=True,
        managed_gemini_config=m_cfg,
        now=now,
    )
    assert r1.is_allowed is False
    assert r1.block_reason == EntitlementBlockReason.SUBSCRIPTION_INACTIVE

    # 2. Expired billing_period.period_end -> BLOCKED
    r2 = await resolve_organization_llm_entitlement(
        _mock_db_scalars([_sub(org_id, "starter", SubscriptionStatus.active)]),
        organization_id=org_id,
        expected_tenant_org_id=org_id,
        billing_period=_bp(org_id, "starter", days=-1),
        prefer_managed_gemini=True,
        managed_gemini_config=m_cfg,
        now=now,
    )
    assert r2.is_allowed is False
    assert r2.block_reason == EntitlementBlockReason.SUBSCRIPTION_INACTIVE

    # 3. Missing subscription -> BLOCKED (even with caller prefer_managed_gemini=True)
    r3 = await resolve_organization_llm_entitlement(
        _mock_db_scalars([]),
        organization_id=org_id,
        expected_tenant_org_id=org_id,
        billing_period=_bp(org_id, "starter"),
        prefer_managed_gemini=True,
        managed_gemini_config=m_cfg,
        now=now,
    )
    assert r3.is_allowed is False
    assert r3.block_reason == EntitlementBlockReason.SUBSCRIPTION_NOT_FOUND

    # 4. Paused / unpaid / canceled subscriptions -> BLOCKED
    for st in (
        SubscriptionStatus.paused,
        SubscriptionStatus.unpaid,
        SubscriptionStatus.canceled,
    ):
        r_st = await resolve_organization_llm_entitlement(
            _mock_db_scalars([_sub(org_id, "starter", st)]),
            organization_id=org_id,
            expected_tenant_org_id=org_id,
            billing_period=_bp(org_id, "starter"),
            prefer_managed_gemini=True,
            managed_gemini_config=m_cfg,
            now=now,
        )
        assert r_st.is_allowed is False
        assert r_st.block_reason == EntitlementBlockReason.SUBSCRIPTION_INACTIVE

    # 5. Free subscription row cannot authorize PAID_MANAGED_GEMINI
    r5 = await resolve_organization_llm_entitlement(
        _mock_db_scalars([_sub(org_id, "free", SubscriptionStatus.active)]),
        organization_id=org_id,
        expected_tenant_org_id=org_id,
        billing_period=_bp(org_id, "starter"),
        prefer_managed_gemini=True,
        managed_gemini_config=m_cfg,
        now=now,
    )
    assert r5.is_allowed is False
    assert r5.block_reason == EntitlementBlockReason.SUBSCRIPTION_INACTIVE
    assert r5.mode != InferenceEntitlementMode.PAID_MANAGED_GEMINI

    # 6. Expired past_due grace period -> BLOCKED
    past_due = _sub(org_id, "starter", SubscriptionStatus.past_due)
    past_due.past_due_since = now - timedelta(days=30)
    r6 = await resolve_organization_llm_entitlement(
        _mock_db_scalars([past_due]),
        organization_id=org_id,
        expected_tenant_org_id=org_id,
        billing_period=_bp(org_id, "starter"),
        prefer_managed_gemini=True,
        managed_gemini_config=m_cfg,
        now=now,
    )
    assert r6.is_allowed is False
    assert r6.block_reason == EntitlementBlockReason.GRACE_PERIOD_EXPIRED


@pytest.mark.asyncio
async def test_f421_byok_revoked_and_cross_org_credential_rejected() -> None:
    org_id = uuid.uuid4()
    bot_id = uuid.uuid4()
    key_id = uuid.uuid4()
    bot = Chatbot(id=bot_id, organization_id=org_id, name="Bot")
    cfg = ChatbotProviderConfig(
        id=uuid.uuid4(),
        chatbot_id=bot_id,
        organization_id=org_id,
        billing_mode="byok",
        provider="openai",
        model_name="gpt-4o-mini",
        provider_key_id=key_id,
    )
    revoked = OrganizationAIProviderKey(
        id=key_id,
        organization_id=org_id,
        provider="openai",
        encrypted_secret=b"enc",
        encrypted_dek=b"dek",
        nonce=b"123456789012",
        kek_version="v1",
        status="revoked",
        revoked_at=_now(),
        last_validated_at=_now() - timedelta(days=1),
    )
    with pytest.raises(ChatbotProviderConfigError, match="inactive or revoked"):
        await resolve_chatbot_authorized_provider(
            _seq_db([[bot], [cfg], [revoked]]),
            chatbot_id=bot_id,
            expected_tenant_org_id=org_id,
            billing_period=_bp(org_id, "starter"),
            now=_now(),
        )

    # Cross-org / missing key row fails closed
    with pytest.raises(ChatbotProviderConfigError, match="not found"):
        await resolve_chatbot_authorized_provider(
            _seq_db([[bot], [cfg], []]),
            chatbot_id=bot_id,
            expected_tenant_org_id=org_id,
            billing_period=_bp(org_id, "starter"),
            now=_now(),
        )

