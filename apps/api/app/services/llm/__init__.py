"""LLM services package."""

from app.services.llm.anthropic import (
    AnthropicKeyValidator,
    AnthropicProvider,
    register_anthropic_validator,
)
from app.services.llm.base import (
    BaseLLMProvider,
    LLMConfigurationError,
    LLMError,
    LLMMessage,
    LLMProviderError,
    LLMResponse,
    LLMTimeoutError,
    LLMUsage,
)
from app.services.llm.context import build_conversation_context
from app.services.llm.entitlements import (
    BYOKProviderConfig,
    EntitlementBlockReason,
    InferenceEntitlementMode,
    OrganizationEntitlement,
    TrialCreditStatus,
    resolve_organization_llm_entitlement,
    resolve_provider_for_entitlement,
)
from app.services.llm.groq import GroqProvider
from app.services.llm.mock import MockLLMProvider
from app.services.llm.orchestrator import (
    OrchestrationResult,
    OrchestratorErrorCode,
    orchestrate_assistant_reply,
)
from app.services.llm.provider_factory import (
    BYOKCredentialResolutionError,
    build_byok_provider,
    load_active_validated_byok_credential,
    resolve_authorized_llm_provider,
)
from app.services.llm.service import (
    AIGenerationResult,
    generate_and_persist_assistant_reply,
    get_llm_provider,
    set_llm_provider_for_testing,
)

__all__ = [
    "AnthropicKeyValidator",
    "AnthropicProvider",
    "BaseLLMProvider",
    "GroqProvider",
    "LLMConfigurationError",
    "LLMError",
    "LLMMessage",
    "LLMProviderError",
    "LLMResponse",
    "LLMTimeoutError",
    "LLMUsage",
    "MockLLMProvider",
    "build_conversation_context",
    "AIGenerationResult",
    "generate_and_persist_assistant_reply",
    "get_llm_provider",
    "set_llm_provider_for_testing",
    "OrchestrationResult",
    "OrchestratorErrorCode",
    "orchestrate_assistant_reply",
    "BYOKCredentialResolutionError",
    "BYOKProviderConfig",
    "EntitlementBlockReason",
    "InferenceEntitlementMode",
    "OrganizationEntitlement",
    "TrialCreditStatus",
    "build_byok_provider",
    "load_active_validated_byok_credential",
    "resolve_authorized_llm_provider",
    "resolve_organization_llm_entitlement",
    "resolve_provider_for_entitlement",
    "register_anthropic_validator",
]
