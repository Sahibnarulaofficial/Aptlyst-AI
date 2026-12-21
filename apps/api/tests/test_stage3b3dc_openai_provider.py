"""Stage 3B.3-D-C offline tests: OpenAI BYOK adapter and non-billable key validator."""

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
from app.services.llm.http_transport import ClassifiedProviderError, ProviderErrorCategory
from app.services.llm.openai import (
    OPENAI_CHAT_COMPLETIONS_URL,
    OPENAI_MODELS_URL,
    OpenAIKeyValidator,
    OpenAIProvider,
    register_openai_validator,
)

SENTINEL_KEY = "sk-SENTINEL-OPENAI-SECRET-112233"


def _valid_completion_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": "chatcmpl-body-1",
        "model": "gpt-4o-mini-2026-01-01",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "Hello from OpenAI!"},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 120,
            "completion_tokens": 40,
            "total_tokens": 160,
            "prompt_tokens_details": {"cached_tokens": 30},
            "completion_tokens_details": {"reasoning_tokens": 15},
        },
    }
    payload.update(overrides)
    return payload


def test_openai_provider_init_validation_and_repr() -> None:
    with pytest.raises(LLMConfigurationError):
        OpenAIProvider("", "gpt-4o-mini")
    with pytest.raises(LLMConfigurationError):
        OpenAIProvider(SENTINEL_KEY, "   ")
    p = OpenAIProvider(SENTINEL_KEY, "gpt-4o-mini")
    assert p.provider_name == "openai"
    assert SENTINEL_KEY not in repr(p)


@pytest.mark.asyncio
async def test_openai_generate_reply_success_and_usage_mapping() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            headers={"x-request-id": "req_oai_header_99"},
            json=_valid_completion_payload(),
        )

    provider = OpenAIProvider(SENTINEL_KEY, "gpt-4o-mini", transport=httpx.MockTransport(handler))
    res = await provider.generate_reply(
        messages=[
            LLMMessage(role="user", content="Hi"),
            LLMMessage(role="assistant", content="Hello"),
            LLMMessage(role="user", content="How are you?"),
        ],
        system_prompt="Be concise.",
        temperature=0.3,
        max_tokens=256,
    )

    assert captured["url"] == OPENAI_CHAT_COMPLETIONS_URL
    assert captured["auth"] == f"Bearer {SENTINEL_KEY}"
    assert captured["body"]["model"] == "gpt-4o-mini"
    assert captured["body"]["messages"][0] == {"role": "system", "content": "Be concise."}
    assert len(captured["body"]["messages"]) == 4
    assert captured["body"]["max_tokens"] == 256
    assert captured["body"]["temperature"] == 0.3

    assert res.content == "Hello from OpenAI!"
    assert res.model == "gpt-4o-mini-2026-01-01"
    assert res.finish_reason == "stop"
    assert res.request_id == "req_oai_header_99"
    assert res.latency_ms >= 0
    # Reasoning tokens remain included in completion_tokens (never double-counted)
    assert res.usage.prompt_tokens == 120
    assert res.usage.completion_tokens == 40
    assert res.usage.total_tokens == 160
    assert res.usage.cached_prompt_tokens == 30


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutator",
    [
        lambda p: p.pop("choices"),
        lambda p: p.__setitem__("choices", []),
        lambda p: p["choices"][0].pop("message"),
        lambda p: p["choices"][0]["message"].__setitem__("content", None),
        lambda p: p.pop("model"),
        lambda p: p["choices"][0].pop("finish_reason"),
        lambda p: p.pop("usage"),
        lambda p: p["usage"].__setitem__("prompt_tokens", -1),
        lambda p: p["usage"].__setitem__("completion_tokens", True),
        lambda p: p["usage"].__setitem__("prompt_tokens_details", {"cached_tokens": 999}),
        lambda p: p["usage"].__setitem__("prompt_tokens_details", {"cached_tokens": False}),
    ],
)
async def test_openai_invalid_response_or_usage_fails_ambiguous(mutator) -> None:
    payload = _valid_completion_payload()
    mutator(payload)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    provider = OpenAIProvider(SENTINEL_KEY, "gpt-4o-mini", transport=httpx.MockTransport(handler))
    with pytest.raises(ClassifiedProviderError) as exc_info:
        await provider.generate_reply([LLMMessage(role="user", content="Hi")])
    assert exc_info.value.category == ProviderErrorCategory.MALFORMED_RESPONSE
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
        (413, ProviderErrorCategory.INVALID_REQUEST, True),
        (422, ProviderErrorCategory.INVALID_REQUEST, True),
        (429, ProviderErrorCategory.RATE_LIMITED, False),
        (500, ProviderErrorCategory.SERVER_ERROR, False),
        (503, ProviderErrorCategory.SERVER_ERROR, False),
    ],
)
async def test_openai_http_error_classification_and_sanitization(
    status_code: int,
    expected_cat: ProviderErrorCategory,
    expected_definite: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            headers={"x-request-id": "req_oai_err"},
            text=f'{{"error": "echo {SENTINEL_KEY}"}}',
        )

    provider = OpenAIProvider(SENTINEL_KEY, "gpt-4o-mini", transport=httpx.MockTransport(handler))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ClassifiedProviderError) as exc_info:
            await provider.generate_reply([LLMMessage(role="user", content="Hi")])

    err = exc_info.value
    assert err.category == expected_cat
    assert err.is_definite_rejection is expected_definite
    assert err.status_code == status_code
    assert err.request_id == "req_oai_err"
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
async def test_openai_transport_errors_and_cancellation(
    exc_factory,
    expected_cls: type[Exception],
    expected_definite: bool | None,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc_factory(request)

    provider = OpenAIProvider(SENTINEL_KEY, "gpt-4o-mini", transport=httpx.MockTransport(handler))
    with pytest.raises(expected_cls) as exc_info:
        await provider.generate_reply([LLMMessage(role="user", content="Hi")])
    assert exc_info.value.__cause__ is None
    assert SENTINEL_KEY not in str(exc_info.value)
    if expected_definite is not None:
        assert exc_info.value.is_definite_rejection is expected_definite

    async def cancel_handler(request: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError()

    cancel_provider = OpenAIProvider(SENTINEL_KEY, "gpt-4o-mini", transport=httpx.MockTransport(cancel_handler))
    with pytest.raises(asyncio.CancelledError):
        await cancel_provider.generate_reply([LLMMessage(role="user", content="Hi")])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "body", "expected_status"),
    [
        (200, {"data": [{"id": "gpt-4o-mini"}]}, BYOKValidationStatus.VALID),
        (200, {"unexpected": True}, BYOKValidationStatus.PROVIDER_UNAVAILABLE),
        (401, {"error": f"bad {SENTINEL_KEY}"}, BYOKValidationStatus.INVALID),
        (403, {"error": f"denied {SENTINEL_KEY}"}, BYOKValidationStatus.INVALID),
        (429, {"error": "rate"}, BYOKValidationStatus.RATE_LIMITED),
        (500, {"error": "boom"}, BYOKValidationStatus.PROVIDER_UNAVAILABLE),
    ],
)
async def test_openai_key_validator_outcomes_and_registry(
    status_code: int,
    body: dict[str, Any],
    expected_status: BYOKValidationStatus,
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(status_code, json=body)

    registry = BYOKValidatorRegistry()
    register_openai_validator(registry, transport=httpx.MockTransport(handler))
    assert isinstance(registry.get("gemini"), UnconfiguredBYOKKeyValidator)
    assert isinstance(registry.get("claude"), UnconfiguredBYOKKeyValidator)

    res = await registry.validate_key(provider="openai", api_key=SecretStr(SENTINEL_KEY))
    assert captured["method"] == "GET"
    assert captured["url"] == OPENAI_MODELS_URL
    assert captured["auth"] == f"Bearer {SENTINEL_KEY}"
    assert res.status == expected_status
    assert SENTINEL_KEY not in res.message


@pytest.mark.asyncio
async def test_openai_validator_timeout_network_error_and_cancellation() -> None:
    def timeout_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(SENTINEL_KEY, request=req)

    v_to = OpenAIKeyValidator(transport=httpx.MockTransport(timeout_handler))
    r_to = await v_to.validate_key(provider="openai", api_key=SecretStr(SENTINEL_KEY))
    assert r_to.status == BYOKValidationStatus.TIMEOUT
    assert SENTINEL_KEY not in r_to.message

    def net_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(SENTINEL_KEY, request=req)

    v_net = OpenAIKeyValidator(transport=httpx.MockTransport(net_handler))
    r_net = await v_net.validate_key(provider="openai", api_key=SecretStr(SENTINEL_KEY))
    assert r_net.status == BYOKValidationStatus.PROVIDER_UNAVAILABLE
    assert SENTINEL_KEY not in r_net.message

    async def cancel_handler(req: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError()

    v_cancel = OpenAIKeyValidator(transport=httpx.MockTransport(cancel_handler))
    with pytest.raises(asyncio.CancelledError):
        await v_cancel.validate_key(provider="openai", api_key=SecretStr(SENTINEL_KEY))
