"""Offline regression tests for Stage E.1 adapter audit & completion."""

from __future__ import annotations

import json

import httpx
from pydantic import SecretStr
import pytest

from app.services.llm.base import (
    LLMConfigurationError,
    LLMMessage,
    LLMProviderError,
    LLMTimeoutError,
    LLMUsage,
)
from app.services.llm.gemini import GeminiProvider
from app.services.llm.http_transport import ClassifiedProviderError
from app.services.llm.mock import MockLLMProvider
from app.services.llm.provider_factory import build_managed_gemini_provider


def _gemini_payload(
    *,
    prompt: int = 100,
    candidates: int = 40,
    total: int | None = None,
    cached: int | None = None,
    thoughts: int | None = None,
) -> dict:
    usage: dict = {
        "promptTokenCount": prompt,
        "candidatesTokenCount": candidates,
        "totalTokenCount": total if total is not None else prompt + candidates + (thoughts or 0),
    }
    if cached is not None:
        usage["cachedContentTokenCount"] = cached
    if thoughts is not None:
        usage["thoughtsTokenCount"] = thoughts
    return {
        "modelVersion": "gemini-3.5-flash-lite",
        "candidates": [
            {
                "finishReason": "STOP",
                "content": {"parts": [{"text": "Hello from mocked Gemini."}]},
            }
        ],
        "usageMetadata": usage,
    }


def test_llm_usage_thinking_tokens_validation() -> None:
    u = LLMUsage(prompt_tokens=100, completion_tokens=40, total_tokens=165, cached_prompt_tokens=20, thinking_tokens=25)
    assert u.thinking_tokens == 25
    assert LLMUsage().thinking_tokens == 0

    for bad in (-1, True, False, 1.5, "10"):
        with pytest.raises(ValueError):
            LLMUsage(prompt_tokens=10, thinking_tokens=bad)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_gemini_thinking_level_and_thoughts_token_normalization() -> None:
    seen_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=_gemini_payload(prompt=120, candidates=50, cached=20, thoughts=30, total=200))

    provider = GeminiProvider(
        api_key="test-fake-key",
        model_name="gemini-helium",
        thinking_level="low",
        transport=httpx.MockTransport(handler),
    )
    resp = await provider.generate_reply(
        messages=[LLMMessage(role="user", content="Hi")],
        system_prompt="Be concise.",
        max_tokens=256,
    )
    assert seen_bodies[0]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}
    assert resp.usage.prompt_tokens == 120
    assert resp.usage.cached_prompt_tokens == 20
    assert resp.usage.completion_tokens == 50
    assert resp.usage.thinking_tokens == 30
    assert resp.usage.total_tokens == 200

    # Omitted thinking_level leaves request body unchanged
    provider_default = GeminiProvider(
        api_key="test-fake-key",
        model_name="gemini-3.5-flash-lite",
        transport=httpx.MockTransport(handler),
    )
    await provider_default.generate_reply(messages=[LLMMessage(role="user", content="Hi")])
    assert "thinkingConfig" not in seen_bodies[1]["generationConfig"]

    # Invalid thinking_level fails closed
    with pytest.raises(LLMConfigurationError):
        GeminiProvider(api_key="test-fake-key", model_name="gemini-helium", thinking_level="turbo")


@pytest.mark.asyncio
async def test_gemini_rejects_malformed_thoughts_token_count() -> None:
    for bad in (-5, True, "30", 3.5):
        def handler(_req: httpx.Request, b=bad) -> httpx.Response:
            return httpx.Response(200, json=_gemini_payload(total=140, thoughts=b))  # type: ignore[arg-type]

        provider = GeminiProvider(
            api_key="test-fake-key",
            model_name="gemini-helium",
            transport=httpx.MockTransport(handler),
        )
        with pytest.raises(ClassifiedProviderError):
            await provider.generate_reply(messages=[LLMMessage(role="user", content="Hi")])


@pytest.mark.asyncio
async def test_managed_gemini_provider_factory_isolation() -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_gemini_payload(thoughts=10))

    provider = build_managed_gemini_provider(
        api_key=SecretStr("managed-fake-key"),
        model_name="gemini-3.5-flash-lite",
        thinking_level="minimal",
        transport=httpx.MockTransport(handler),
    )
    assert isinstance(provider, GeminiProvider)
    assert provider.thinking_level == "minimal"
    assert "managed-fake-key" not in repr(provider)

    resp = await provider.generate_reply(messages=[LLMMessage(role="user", content="Test")])
    assert resp.usage.thinking_tokens == 10

    with pytest.raises(LLMConfigurationError):
        build_managed_gemini_provider(api_key=SecretStr("   "), model_name="gemini-3.5-flash-lite")
    with pytest.raises(LLMConfigurationError):
        build_managed_gemini_provider(api_key=SecretStr("k"), model_name=" ")


@pytest.mark.asyncio
async def test_mock_provider_deterministic_and_configurable_failures() -> None:
    ok = MockLLMProvider(canned_response="Deterministic reply.")
    r = await ok.generate_reply([LLMMessage(role="user", content="Ping")])
    assert r.content == "Deterministic reply."
    assert r.usage.thinking_tokens == 0

    with pytest.raises(LLMTimeoutError):
        await MockLLMProvider(force_timeout=True).generate_reply([LLMMessage(role="user", content="Ping")])
    with pytest.raises(LLMProviderError) as exc:
        await MockLLMProvider(force_error="boom", force_error_is_definite=False).generate_reply(
            [LLMMessage(role="user", content="Ping")]
        )
    assert exc.value.is_definite_rejection is False
