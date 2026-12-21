"""Stage 3B.3-D-D offline tests: Google Gemini BYOK adapter and non-billable key validator."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.services.llm.base import LLMConfigurationError, LLMMessage, LLMTimeoutError
from app.services.llm.byok_validator import (
    BYOKValidationStatus,
    BYOKValidatorRegistry,
    UnconfiguredBYOKKeyValidator,
)
from app.services.llm.gemini import (
    GEMINI_API_BASE_URL,
    GEMINI_MODELS_URL,
    GeminiKeyValidator,
    GeminiProvider,
    register_gemini_validator,
)
from app.services.llm.http_transport import ClassifiedProviderError, ProviderErrorCategory

SENTINEL_KEY = "AIza-SENTINEL-GEMINI-KEY-778899"


def _valid_gemini_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "modelVersion": "gemini-2.5-flash",
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"text": "Hello "}, {"text": "from Gemini!"}]},
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 80,
            "candidatesTokenCount": 20,
            "totalTokenCount": 100,
            "cachedContentTokenCount": 15,
        },
    }
    payload.update(overrides)
    return payload


def test_gemini_init_validation_and_safe_repr() -> None:
    with pytest.raises(LLMConfigurationError):
        GeminiProvider("", "gemini-2.5-flash")
    with pytest.raises(LLMConfigurationError):
        GeminiProvider(SENTINEL_KEY, "bad/model?key=evil")
    p = GeminiProvider(SENTINEL_KEY, "gemini-2.5-flash")
    assert p.provider_name == "gemini"
    assert SENTINEL_KEY not in repr(p)


@pytest.mark.asyncio
async def test_gemini_generate_reply_header_auth_mapping_and_usage() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["header_key"] = request.headers.get("x-goog-api-key")
        captured["raw_body"] = request.content.decode("utf-8")
        captured["body"] = json.loads(captured["raw_body"])
        return httpx.Response(
            200,
            headers={"x-goog-request-id": "gem_req_42"},
            json=_valid_gemini_payload(),
        )

    provider = GeminiProvider(SENTINEL_KEY, "gemini-2.5-flash", transport=httpx.MockTransport(handler))
    res = await provider.generate_reply(
        messages=[
            LLMMessage(role="user", content="Hi"),
            LLMMessage(role="assistant", content="Hello"),
            LLMMessage(role="user", content="Question"),
        ],
        system_prompt="Be helpful.",
        temperature=0.4,
        max_tokens=300,
    )

    assert captured["url"] == f"{GEMINI_API_BASE_URL}/v1beta/models/gemini-2.5-flash:generateContent"
    assert SENTINEL_KEY not in captured["url"]
    assert "?" not in captured["url"]
    assert captured["header_key"] == SENTINEL_KEY
    assert SENTINEL_KEY not in captured["raw_body"]

    body = captured["body"]
    assert body["systemInstruction"] == {"parts": [{"text": "Be helpful."}]}
    assert body["contents"] == [
        {"role": "user", "parts": [{"text": "Hi"}]},
        {"role": "model", "parts": [{"text": "Hello"}]},
        {"role": "user", "parts": [{"text": "Question"}]},
    ]
    assert body["generationConfig"] == {"temperature": 0.4, "maxOutputTokens": 300}

    assert res.content == "Hello from Gemini!"
    assert res.model == "gemini-2.5-flash"
    assert res.finish_reason == "STOP"
    assert res.request_id == "gem_req_42"
    assert res.usage.prompt_tokens == 80
    assert res.usage.completion_tokens == 20
    assert res.usage.total_tokens == 100
    assert res.usage.cached_prompt_tokens == 15


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutator",
    [
        lambda p: p.__setitem__("promptFeedback", {"blockReason": "SAFETY"}),
        lambda p: p["candidates"][0].__setitem__("finishReason", "SAFETY"),
        lambda p: p.pop("modelVersion"),
        lambda p: p.pop("candidates"),
        lambda p: p.__setitem__("candidates", []),
        lambda p: p["candidates"][0].pop("content"),
        lambda p: p["candidates"][0]["content"].__setitem__("parts", []),
        lambda p: p["candidates"][0]["content"].__setitem__("parts", [{"inlineData": {}}]),
        lambda p: p["candidates"][0].pop("finishReason"),
        lambda p: p.pop("usageMetadata"),
        lambda p: p["usageMetadata"].__setitem__("promptTokenCount", -5),
        lambda p: p["usageMetadata"].__setitem__("candidatesTokenCount", True),
        lambda p: p["usageMetadata"].__setitem__("cachedContentTokenCount", 500),
        lambda p: p["usageMetadata"].__setitem__("cachedContentTokenCount", False),
    ],
)
async def test_gemini_invalid_or_blocked_responses_fail_ambiguous(mutator) -> None:
    payload = _valid_gemini_payload()
    mutator(payload)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    provider = GeminiProvider(SENTINEL_KEY, "gemini-2.5-flash", transport=httpx.MockTransport(handler))
    with pytest.raises(ClassifiedProviderError) as exc_info:
        await provider.generate_reply([LLMMessage(role="user", content="Hi")])
    assert exc_info.value.is_definite_rejection is False
    assert exc_info.value.status_code == 200
    assert SENTINEL_KEY not in str(exc_info.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "expected_cat", "expected_definite"),
    [
        (400, ProviderErrorCategory.INVALID_REQUEST, True),
        (401, ProviderErrorCategory.AUTHENTICATION_REJECTED, True),
        (403, ProviderErrorCategory.AUTHENTICATION_REJECTED, True),
        (404, ProviderErrorCategory.INVALID_REQUEST, True),
        (429, ProviderErrorCategory.RATE_LIMITED, False),
        (500, ProviderErrorCategory.SERVER_ERROR, False),
        (503, ProviderErrorCategory.SERVER_ERROR, False),
    ],
)
async def test_gemini_http_error_classification_and_sanitization(
    status_code: int,
    expected_cat: ProviderErrorCategory,
    expected_definite: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            text=f'{{"error": {{"message": "leak {SENTINEL_KEY}"}}}}',
        )

    provider = GeminiProvider(SENTINEL_KEY, "gemini-2.5-flash", transport=httpx.MockTransport(handler))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ClassifiedProviderError) as exc_info:
            await provider.generate_reply([LLMMessage(role="user", content="Hi")])

    err = exc_info.value
    assert err.category == expected_cat
    assert err.is_definite_rejection is expected_definite
    assert SENTINEL_KEY not in str(err)
    assert SENTINEL_KEY not in json.dumps(err.to_diagnostic_dict())
    assert SENTINEL_KEY not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_factory", "expected_cls", "expected_definite"),
    [
        (lambda req: httpx.ConnectTimeout(SENTINEL_KEY, request=req), ClassifiedProviderError, True),
        (lambda req: httpx.ConnectError(SENTINEL_KEY, request=req), ClassifiedProviderError, True),
        (lambda req: httpx.ReadTimeout(SENTINEL_KEY, request=req), LLMTimeoutError, None),
        (lambda req: httpx.WriteTimeout(SENTINEL_KEY, request=req), LLMTimeoutError, None),
        (lambda req: httpx.PoolTimeout(SENTINEL_KEY, request=req), LLMTimeoutError, None),
        (lambda req: httpx.RemoteProtocolError(SENTINEL_KEY, request=req), ClassifiedProviderError, False),
    ],
)
async def test_gemini_transport_errors_and_cancellation(
    exc_factory,
    expected_cls: type[Exception],
    expected_definite: bool | None,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc_factory(request)

    provider = GeminiProvider(SENTINEL_KEY, "gemini-2.5-flash", transport=httpx.MockTransport(handler))
    with pytest.raises(expected_cls) as exc_info:
        await provider.generate_reply([LLMMessage(role="user", content="Hi")])
    assert exc_info.value.__cause__ is None
    assert SENTINEL_KEY not in str(exc_info.value)
    if expected_definite is not None:
        assert exc_info.value.is_definite_rejection is expected_definite

    async def cancel_handler(request: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError()

    cp = GeminiProvider(SENTINEL_KEY, "gemini-2.5-flash", transport=httpx.MockTransport(cancel_handler))
    with pytest.raises(asyncio.CancelledError):
        await cp.generate_reply([LLMMessage(role="user", content="Hi")])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "body", "expected_status"),
    [
        (200, {"models": [{"name": "models/gemini-2.5-flash"}]}, BYOKValidationStatus.VALID),
        (200, {"unexpected": True}, BYOKValidationStatus.PROVIDER_UNAVAILABLE),
        (401, {"error": f"bad {SENTINEL_KEY}"}, BYOKValidationStatus.INVALID),
        (403, {"error": f"denied {SENTINEL_KEY}"}, BYOKValidationStatus.INVALID),
        (429, {"error": "rate"}, BYOKValidationStatus.RATE_LIMITED),
        (500, {"error": "boom"}, BYOKValidationStatus.PROVIDER_UNAVAILABLE),
    ],
)
async def test_gemini_validator_outcomes_and_header_only_auth(
    status_code: int,
    body: dict[str, Any],
    expected_status: BYOKValidationStatus,
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["url"] = str(request.url)
        captured["header_key"] = request.headers.get("x-goog-api-key")
        return httpx.Response(status_code, json=body)

    registry = BYOKValidatorRegistry()
    register_gemini_validator(registry, transport=httpx.MockTransport(handler))
    assert isinstance(registry.get("openai"), UnconfiguredBYOKKeyValidator)
    assert isinstance(registry.get("claude"), UnconfiguredBYOKKeyValidator)

    res = await registry.validate_key(provider="gemini", api_key=SecretStr(SENTINEL_KEY))
    assert captured["method"] == "GET"
    assert captured["url"] == GEMINI_MODELS_URL
    assert SENTINEL_KEY not in captured["url"]
    assert "?" not in captured["url"]
    assert captured["header_key"] == SENTINEL_KEY
    assert res.status == expected_status
    assert SENTINEL_KEY not in res.message


@pytest.mark.asyncio
async def test_gemini_validator_timeout_network_error_and_cancellation() -> None:
    def timeout_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(SENTINEL_KEY, request=req)

    r_to = await GeminiKeyValidator(transport=httpx.MockTransport(timeout_handler)).validate_key(
        provider="gemini", api_key=SecretStr(SENTINEL_KEY)
    )
    assert r_to.status == BYOKValidationStatus.TIMEOUT
    assert SENTINEL_KEY not in r_to.message

    def net_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(SENTINEL_KEY, request=req)

    r_net = await GeminiKeyValidator(transport=httpx.MockTransport(net_handler)).validate_key(
        provider="gemini", api_key=SecretStr(SENTINEL_KEY)
    )
    assert r_net.status == BYOKValidationStatus.PROVIDER_UNAVAILABLE
    assert SENTINEL_KEY not in r_net.message

    async def cancel_handler(req: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await GeminiKeyValidator(transport=httpx.MockTransport(cancel_handler)).validate_key(
            provider="gemini", api_key=SecretStr(SENTINEL_KEY)
        )
