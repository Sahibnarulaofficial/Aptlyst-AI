"""Deterministic unit tests for the Groq LLM provider adapter.

All tests use httpx.MockTransport for offline operation — zero real network
calls, zero real API keys, zero external dependencies.

Coverage:
- Correct endpoint, headers, model ID, request body, system prompt ordering
- Successful GPT-OSS response parsing
- Token usage extraction and validation
- Request ID and latency metadata
- Missing API key / empty model → LLMConfigurationError
- Invalid response structure (missing choices, message, content)
- Missing or malformed usage → ambiguous LLMProviderError
- Negative / inconsistent token counts → ambiguous LLMProviderError
- HTTP 400/401/403/404/413/422 → definite LLMProviderError
- HTTP 429 → ambiguous LLMProviderError (Groq ambiguity policy)
- HTTP 5xx → ambiguous LLMProviderError
- Connect timeout → definite LLMProviderError
- Connect error → definite LLMProviderError
- Read/write/pool timeout → LLMTimeoutError (ambiguous)
- API key redaction in error messages
- Prompt content not logged / not in error messages
- Missing pricing fails closed (PRE_DISPATCH_FAILURE via orchestrator)
- Groq never resolves to MOCK_GPT_4O_MINI_PRICING
- Exact pricing conversion and rounding (openai/gpt-oss-120b)
- Cached-token accounting: tested as a known Stage 3B.2 limitation
- Existing mock and disabled provider behavior unchanged
- Config validation: groq_api_key required when llm_provider='groq'
"""

import json
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
import pytest_asyncio

from app.services.billing.pricing import (
    DEV_MOCK_PRICING_VERSION,
    GROQ_GPT_OSS_120B_PRICING,
    GROQ_PRICING_VERSION,
    MOCK_GPT_4O_MINI_PRICING,
    ModelPricingNotFoundError,
    calculate_token_cost_micros,
    calculate_turn_cost,
    get_model_pricing,
)
from app.services.llm.base import (
    LLMConfigurationError,
    LLMMessage,
    LLMProviderError,
    LLMResponse,
    LLMTimeoutError,
)
from app.services.llm.groq import (
    GROQ_CHAT_COMPLETIONS_URL,
    GroqProvider,
    _DEFINITE_REJECTION_STATUS_CODES,
)
from app.services.llm.mock import MockLLMProvider
from app.services.llm.service import get_llm_provider, set_llm_provider_for_testing

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_VALID_API_KEY = "gsk_test_key_not_a_real_key_123456"
_VALID_MODEL = "openai/gpt-oss-120b"

_DEFAULT_MESSAGES = [
    LLMMessage(role="user", content="Hello, how are you?"),
]


def _make_success_response(
    content: str = "I am doing well, thank you!",
    prompt_tokens: int = 15,
    completion_tokens: int = 10,
    total_tokens: int = 25,
    request_id: str = "chatcmpl-test-abc123",
    finish_reason: str = "stop",
) -> dict[str, Any]:
    return {
        "id": request_id,
        "object": "chat.completion",
        "model": _VALID_MODEL,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": finish_reason,
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        },
    }


def _mock_transport(response_body: dict | None = None, status_code: int = 200) -> httpx.MockTransport:
    """Return an httpx.MockTransport that returns a fixed response."""
    body = json.dumps(response_body or _make_success_response()).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=status_code, content=body)

    return httpx.MockTransport(handler)


def _raising_transport(exc: Exception) -> httpx.MockTransport:
    """Return a transport that raises the given exception."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return httpx.MockTransport(handler)


def _make_provider(
    api_key: str = _VALID_API_KEY,
    model: str = _VALID_MODEL,
    transport: httpx.AsyncBaseTransport | None = None,
) -> GroqProvider:
    return GroqProvider(api_key=api_key, model_name=model, transport=transport)


# ===========================================================================
# 1. Configuration validation
# ===========================================================================


def test_groq_provider_missing_api_key_raises() -> None:
    """Empty API key must raise LLMConfigurationError immediately."""
    with pytest.raises(LLMConfigurationError, match="API key"):
        GroqProvider(api_key="", model_name=_VALID_MODEL)


def test_groq_provider_whitespace_api_key_raises() -> None:
    """Whitespace-only API key must raise LLMConfigurationError."""
    with pytest.raises(LLMConfigurationError, match="API key"):
        GroqProvider(api_key="   ", model_name=_VALID_MODEL)


def test_groq_provider_missing_model_raises() -> None:
    """Empty model name must raise LLMConfigurationError."""
    with pytest.raises(LLMConfigurationError, match="model_name"):
        GroqProvider(api_key=_VALID_API_KEY, model_name="")


def test_groq_provider_whitespace_model_raises() -> None:
    """Whitespace-only model name must raise LLMConfigurationError."""
    with pytest.raises(LLMConfigurationError, match="model_name"):
        GroqProvider(api_key=_VALID_API_KEY, model_name="   ")


def test_groq_provider_valid_construction() -> None:
    """Valid construction must not raise and must set attributes correctly."""
    provider = _make_provider()
    assert provider.model_name == _VALID_MODEL
    assert provider.provider_name == "groq"
    # API key must NOT be directly accessible as a plain attribute
    assert not hasattr(provider, "api_key")


# ===========================================================================
# 2. Successful request / response round-trip
# ===========================================================================


@pytest.mark.asyncio
async def test_groq_success_response_parsing() -> None:
    """A well-formed HTTP 200 response must yield a correct LLMResponse."""
    transport = _mock_transport(_make_success_response(
        content="I am well!",
        prompt_tokens=20,
        completion_tokens=5,
        total_tokens=25,
        request_id="chatcmpl-123",
    ))
    provider = _make_provider(transport=transport)
    response = await provider.generate_reply(_DEFAULT_MESSAGES)

    assert response.content == "I am well!"
    assert response.model == _VALID_MODEL
    assert response.usage.prompt_tokens == 20
    assert response.usage.completion_tokens == 5
    assert response.usage.total_tokens == 25
    assert response.finish_reason == "stop"
    assert response.request_id == "chatcmpl-123"
    assert response.latency_ms >= 0


@pytest.mark.asyncio
async def test_groq_latency_ms_is_set() -> None:
    """latency_ms must be a non-negative integer on success."""
    transport = _mock_transport(_make_success_response())
    provider = _make_provider(transport=transport)
    response = await provider.generate_reply(_DEFAULT_MESSAGES)
    assert isinstance(response.latency_ms, int)
    assert response.latency_ms >= 0


@pytest.mark.asyncio
async def test_groq_request_id_extracted() -> None:
    """request_id from the response body must be extracted."""
    body = _make_success_response(request_id="chatcmpl-xyz")
    transport = _mock_transport(body)
    provider = _make_provider(transport=transport)
    response = await provider.generate_reply(_DEFAULT_MESSAGES)
    assert response.request_id == "chatcmpl-xyz"


@pytest.mark.asyncio
async def test_groq_missing_request_id_is_none() -> None:
    """When response has no 'id', request_id must be None (not an error)."""
    body = _make_success_response()
    del body["id"]
    transport = _mock_transport(body)
    provider = _make_provider(transport=transport)
    response = await provider.generate_reply(_DEFAULT_MESSAGES)
    assert response.request_id is None


# ===========================================================================
# 3. Request body and header validation
# ===========================================================================


@pytest.mark.asyncio
async def test_groq_correct_endpoint_used() -> None:
    """The request must be sent to exactly the Groq Chat Completions URL."""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, content=json.dumps(_make_success_response()).encode())

    transport = httpx.MockTransport(handler)
    provider = _make_provider(transport=transport)
    await provider.generate_reply(_DEFAULT_MESSAGES)

    assert len(captured) == 1
    assert str(captured[0].url) == GROQ_CHAT_COMPLETIONS_URL


@pytest.mark.asyncio
async def test_groq_authorization_header_present() -> None:
    """The Authorization header must be 'Bearer <api_key>'."""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, content=json.dumps(_make_success_response()).encode())

    transport = httpx.MockTransport(handler)
    provider = _make_provider(api_key=_VALID_API_KEY, transport=transport)
    await provider.generate_reply(_DEFAULT_MESSAGES)

    auth = captured[0].headers.get("authorization", "")
    assert auth == f"Bearer {_VALID_API_KEY}"


@pytest.mark.asyncio
async def test_groq_request_body_model_id() -> None:
    """The model ID in the JSON body must match the configured model name."""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, content=json.dumps(_make_success_response()).encode())

    transport = httpx.MockTransport(handler)
    provider = _make_provider(transport=transport)
    await provider.generate_reply(_DEFAULT_MESSAGES)

    body = json.loads(captured[0].content)
    assert body["model"] == _VALID_MODEL


@pytest.mark.asyncio
async def test_groq_system_prompt_prepended_first() -> None:
    """The system prompt must appear as the first message with role='system'."""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, content=json.dumps(_make_success_response()).encode())

    transport = httpx.MockTransport(handler)
    provider = _make_provider(transport=transport)
    await provider.generate_reply(_DEFAULT_MESSAGES, system_prompt="You are a helpful assistant.")

    body = json.loads(captured[0].content)
    messages = body["messages"]
    assert messages[0]["role"] == "system"
    assert messages[0]["content"] == "You are a helpful assistant."


@pytest.mark.asyncio
async def test_groq_no_system_prompt_omits_system_turn() -> None:
    """When system_prompt is None, no system-role message must be sent."""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, content=json.dumps(_make_success_response()).encode())

    transport = httpx.MockTransport(handler)
    provider = _make_provider(transport=transport)
    await provider.generate_reply(_DEFAULT_MESSAGES, system_prompt=None)

    body = json.loads(captured[0].content)
    system_turns = [m for m in body["messages"] if m["role"] == "system"]
    assert len(system_turns) == 0


@pytest.mark.asyncio
async def test_groq_message_ordering_preserved() -> None:
    """Multi-turn messages must appear in chronological order after the system prompt."""
    messages = [
        LLMMessage(role="user", content="First message"),
        LLMMessage(role="assistant", content="First reply"),
        LLMMessage(role="user", content="Second message"),
    ]
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, content=json.dumps(_make_success_response()).encode())

    transport = httpx.MockTransport(handler)
    provider = _make_provider(transport=transport)
    await provider.generate_reply(messages, system_prompt="Sys")

    body = json.loads(captured[0].content)
    # messages[0] = system, then user, assistant, user in order
    assert body["messages"][0]["role"] == "system"
    assert body["messages"][1]["content"] == "First message"
    assert body["messages"][2]["content"] == "First reply"
    assert body["messages"][3]["content"] == "Second message"


@pytest.mark.asyncio
async def test_groq_max_tokens_and_temperature_in_body() -> None:
    """max_tokens and temperature must appear in the request body."""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, content=json.dumps(_make_success_response()).encode())

    transport = httpx.MockTransport(handler)
    provider = _make_provider(transport=transport)
    await provider.generate_reply(_DEFAULT_MESSAGES, max_tokens=512, temperature=0.3)

    body = json.loads(captured[0].content)
    assert body["max_tokens"] == 512
    assert body["temperature"] == 0.3


# ===========================================================================
# 4. HTTP error classification
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", sorted(_DEFINITE_REJECTION_STATUS_CODES))
async def test_groq_definite_rejection_status_codes(status_code: int) -> None:
    """HTTP 400/401/403/404/413/422 must raise definite LLMProviderError."""
    transport = _mock_transport({}, status_code=status_code)
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply(_DEFAULT_MESSAGES)
    err = exc_info.value
    assert err.is_definite_rejection is True
    assert err.status_code == status_code


@pytest.mark.asyncio
async def test_groq_http_429_is_ambiguous() -> None:
    """HTTP 429 must be ambiguous (not a definite rejection) per Groq's policy."""
    transport = _mock_transport({}, status_code=429)
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply(_DEFAULT_MESSAGES)
    err = exc_info.value
    assert err.is_definite_rejection is False
    assert err.status_code == 429


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [500, 502, 503, 504])
async def test_groq_5xx_is_ambiguous(status_code: int) -> None:
    """HTTP 5xx must raise ambiguous LLMProviderError (reservation is preserved)."""
    transport = _mock_transport({}, status_code=status_code)
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply(_DEFAULT_MESSAGES)
    err = exc_info.value
    assert err.is_definite_rejection is False
    assert err.status_code == status_code


# ===========================================================================
# 5. Network / timeout error classification
# ===========================================================================


@pytest.mark.asyncio
async def test_groq_connect_timeout_is_definite() -> None:
    """ConnectTimeout must raise definite LLMProviderError (never reached provider)."""
    transport = _raising_transport(httpx.ConnectTimeout("timeout"))
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply(_DEFAULT_MESSAGES)
    assert exc_info.value.is_definite_rejection is True


@pytest.mark.asyncio
async def test_groq_connect_error_is_definite() -> None:
    """ConnectError must raise definite LLMProviderError (network unreachable)."""
    transport = _raising_transport(httpx.ConnectError("connection refused"))
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply(_DEFAULT_MESSAGES)
    assert exc_info.value.is_definite_rejection is True


@pytest.mark.asyncio
async def test_groq_read_timeout_is_llm_timeout_error() -> None:
    """ReadTimeout (after connecting) must raise LLMTimeoutError (ambiguous)."""
    transport = _raising_transport(httpx.ReadTimeout("read timed out"))
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMTimeoutError):
        await provider.generate_reply(_DEFAULT_MESSAGES)


@pytest.mark.asyncio
async def test_groq_write_timeout_is_llm_timeout_error() -> None:
    """WriteTimeout must raise LLMTimeoutError (ambiguous — uncertain receipt)."""
    transport = _raising_transport(httpx.WriteTimeout("write timed out"))
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMTimeoutError):
        await provider.generate_reply(_DEFAULT_MESSAGES)


@pytest.mark.asyncio
async def test_groq_pool_timeout_is_llm_timeout_error() -> None:
    """PoolTimeout must raise LLMTimeoutError (ambiguous)."""
    transport = _raising_transport(httpx.PoolTimeout("pool timed out"))
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMTimeoutError):
        await provider.generate_reply(_DEFAULT_MESSAGES)


# ===========================================================================
# 6. Response structure validation
# ===========================================================================


@pytest.mark.asyncio
async def test_groq_missing_choices_raises_ambiguous() -> None:
    """Response without 'choices' must raise ambiguous LLMProviderError."""
    body = _make_success_response()
    del body["choices"]
    transport = _mock_transport(body)
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply(_DEFAULT_MESSAGES)
    assert exc_info.value.is_definite_rejection is False


@pytest.mark.asyncio
async def test_groq_empty_choices_raises_ambiguous() -> None:
    """Response with empty choices list must raise ambiguous LLMProviderError."""
    body = _make_success_response()
    body["choices"] = []
    transport = _mock_transport(body)
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply(_DEFAULT_MESSAGES)
    assert exc_info.value.is_definite_rejection is False


@pytest.mark.asyncio
async def test_groq_missing_message_raises_ambiguous() -> None:
    """choices[0] missing 'message' must raise ambiguous LLMProviderError."""
    body = _make_success_response()
    del body["choices"][0]["message"]
    transport = _mock_transport(body)
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply(_DEFAULT_MESSAGES)
    assert exc_info.value.is_definite_rejection is False


@pytest.mark.asyncio
async def test_groq_missing_content_raises_ambiguous() -> None:
    """choices[0].message missing 'content' must raise ambiguous LLMProviderError."""
    body = _make_success_response()
    del body["choices"][0]["message"]["content"]
    transport = _mock_transport(body)
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply(_DEFAULT_MESSAGES)
    assert exc_info.value.is_definite_rejection is False


@pytest.mark.asyncio
async def test_groq_non_string_content_raises_ambiguous() -> None:
    """choices[0].message.content that is not a string must raise ambiguous error."""
    body = _make_success_response()
    body["choices"][0]["message"]["content"] = 42
    transport = _mock_transport(body)
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply(_DEFAULT_MESSAGES)
    assert exc_info.value.is_definite_rejection is False


@pytest.mark.asyncio
async def test_groq_malformed_json_on_200_raises_ambiguous() -> None:
    """Non-JSON body on HTTP 200 must raise ambiguous LLMProviderError."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<not-json>")

    transport = httpx.MockTransport(handler)
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply(_DEFAULT_MESSAGES)
    assert exc_info.value.is_definite_rejection is False


# ===========================================================================
# 7. Usage validation
# ===========================================================================


@pytest.mark.asyncio
async def test_groq_missing_usage_raises_ambiguous() -> None:
    """Response missing 'usage' on HTTP 200 must raise ambiguous LLMProviderError."""
    body = _make_success_response()
    del body["usage"]
    transport = _mock_transport(body)
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply(_DEFAULT_MESSAGES)
    assert exc_info.value.is_definite_rejection is False


@pytest.mark.asyncio
async def test_groq_negative_prompt_tokens_raises_ambiguous() -> None:
    """Negative prompt_tokens must raise ambiguous LLMProviderError."""
    body = _make_success_response(prompt_tokens=-1, total_tokens=9)
    transport = _mock_transport(body)
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply(_DEFAULT_MESSAGES)
    assert exc_info.value.is_definite_rejection is False


@pytest.mark.asyncio
async def test_groq_negative_completion_tokens_raises_ambiguous() -> None:
    """Negative completion_tokens must raise ambiguous LLMProviderError."""
    body = _make_success_response(completion_tokens=-5, total_tokens=10)
    transport = _mock_transport(body)
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply(_DEFAULT_MESSAGES)
    assert exc_info.value.is_definite_rejection is False


@pytest.mark.asyncio
async def test_groq_non_integer_token_field_raises_ambiguous() -> None:
    """Non-integer prompt_tokens must raise ambiguous LLMProviderError."""
    body = _make_success_response()
    body["usage"]["prompt_tokens"] = "fifteen"
    transport = _mock_transport(body)
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply(_DEFAULT_MESSAGES)
    assert exc_info.value.is_definite_rejection is False


@pytest.mark.asyncio
async def test_groq_inconsistent_total_tokens_logs_warning_but_succeeds(caplog, monkeypatch) -> None:
    """Inconsistent total_tokens logs a warning but must not raise."""
    import logging
    import app.services.llm.groq as groq_module

    monkeypatch.setattr(groq_module.logger, "disabled", False)
    monkeypatch.setattr(groq_module.logger, "propagate", True)

    body = _make_success_response(prompt_tokens=10, completion_tokens=5, total_tokens=99)
    transport = _mock_transport(body)
    provider = _make_provider(transport=transport)
    with caplog.at_level(logging.WARNING, logger="app.services.llm.groq"):
        response = await provider.generate_reply(_DEFAULT_MESSAGES)
    assert response.usage.prompt_tokens == 10
    assert response.usage.completion_tokens == 5
    assert response.usage.total_tokens == 99
    assert any(
        record.levelno == logging.WARNING and "total_tokens=99" in record.getMessage()
        for record in caplog.records
    )


# ===========================================================================
# 8. Secret and prompt redaction
# ===========================================================================


def test_groq_api_key_not_in_config_error_message() -> None:
    """LLMConfigurationError for missing key must not contain the key value."""
    with pytest.raises(LLMConfigurationError) as exc_info:
        GroqProvider(api_key="", model_name=_VALID_MODEL)
    assert _VALID_API_KEY not in str(exc_info.value)


@pytest.mark.asyncio
async def test_groq_api_key_not_in_provider_error_message() -> None:
    """LLMProviderError messages must not contain the API key."""
    transport = _mock_transport({}, status_code=401)
    provider = _make_provider(api_key=_VALID_API_KEY, transport=transport)
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply(_DEFAULT_MESSAGES)
    assert _VALID_API_KEY not in str(exc_info.value)


@pytest.mark.asyncio
async def test_groq_prompt_content_not_in_error_message() -> None:
    """Error messages must not contain prompt message content."""
    sensitive_content = "SECRET_CUSTOMER_DATA_XYZ"
    messages = [LLMMessage(role="user", content=sensitive_content)]
    transport = _mock_transport({}, status_code=400)
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply(messages)
    assert sensitive_content not in str(exc_info.value)


# ===========================================================================
# 9. Pricing catalog — openai/gpt-oss-120b
# ===========================================================================


def test_groq_pricing_lookup_succeeds() -> None:
    """openai/gpt-oss-120b must be in the pricing catalog under GROQ_PRICING_VERSION."""
    pricing = get_model_pricing("openai/gpt-oss-120b", GROQ_PRICING_VERSION)
    assert pricing.model_name == "openai/gpt-oss-120b"
    assert pricing.pricing_version == GROQ_PRICING_VERSION


def test_groq_pricing_input_rate_micros() -> None:
    """Input rate must be 150,000 microdollars per million tokens ($0.15/M)."""
    assert GROQ_GPT_OSS_120B_PRICING.input_rate_micros_per_million == 150_000


def test_groq_pricing_output_rate_micros() -> None:
    """Output rate must be 600,000 microdollars per million tokens ($0.60/M)."""
    assert GROQ_GPT_OSS_120B_PRICING.output_rate_micros_per_million == 600_000


def test_groq_pricing_is_not_mock() -> None:
    """GROQ_GPT_OSS_120B_PRICING must not be classified as a mock pricing entry."""
    assert GROQ_GPT_OSS_120B_PRICING.is_mock is False


def test_groq_pricing_max_tokens_sensible() -> None:
    """max_input_tokens and max_output_tokens must be positive and within model limits."""
    assert GROQ_GPT_OSS_120B_PRICING.max_input_tokens > 0
    assert GROQ_GPT_OSS_120B_PRICING.max_output_tokens > 0
    # Official context window is 131,072; max completion is 65,536
    assert GROQ_GPT_OSS_120B_PRICING.max_input_tokens <= 131_072
    assert GROQ_GPT_OSS_120B_PRICING.max_output_tokens <= 65_536


def test_groq_pricing_input_cost_exact_1m_tokens() -> None:
    """1,000,000 input tokens at $0.15/M must cost exactly 150,000 microdollars."""
    cost = calculate_token_cost_micros(1_000_000, GROQ_GPT_OSS_120B_PRICING.input_rate_micros_per_million)
    assert cost == 150_000


def test_groq_pricing_output_cost_exact_1m_tokens() -> None:
    """1,000,000 output tokens at $0.60/M must cost exactly 600,000 microdollars."""
    cost = calculate_token_cost_micros(1_000_000, GROQ_GPT_OSS_120B_PRICING.output_rate_micros_per_million)
    assert cost == 600_000


def test_groq_pricing_integer_ceiling_rounding() -> None:
    """Fractional micro-dollar costs must be rounded up (ceiling division)."""
    # 1 token at 150,000 microdollars/M = 0.00015 microdollars → rounds up to 1
    cost = calculate_token_cost_micros(1, 150_000)
    assert cost == 1


def test_groq_pricing_turn_cost_calculation() -> None:
    """calculate_turn_cost must correctly combine input and output costs."""
    estimate = calculate_turn_cost(
        GROQ_GPT_OSS_120B_PRICING,
        prompt_tokens=1_000,
        completion_tokens=200,
    )
    # 1000 tokens input @ 150,000 micros/M = (1000 * 150000 + 999999) // 1000000 = 150 micros
    assert estimate.input_cost_micros == 150
    # 200 tokens output @ 600,000 micros/M = (200 * 600000 + 999999) // 1000000 = 120 micros
    assert estimate.output_cost_micros == 120
    assert estimate.total_cost_micros == 270


def test_groq_pricing_not_same_as_mock() -> None:
    """The Groq catalog entry must be a distinct object from MOCK_GPT_4O_MINI_PRICING."""
    assert GROQ_GPT_OSS_120B_PRICING is not MOCK_GPT_4O_MINI_PRICING
    assert GROQ_GPT_OSS_120B_PRICING.model_name != MOCK_GPT_4O_MINI_PRICING.model_name
    assert GROQ_GPT_OSS_120B_PRICING.pricing_version != MOCK_GPT_4O_MINI_PRICING.pricing_version


def test_groq_model_lookup_does_not_fallback_to_mock() -> None:
    """get_model_pricing for openai/gpt-oss-120b must NEVER return mock pricing."""
    pricing = get_model_pricing("openai/gpt-oss-120b", GROQ_PRICING_VERSION)
    assert pricing is not MOCK_GPT_4O_MINI_PRICING
    assert pricing.is_mock is False


def test_missing_pricing_raises_not_fallback() -> None:
    """get_model_pricing for an unknown model must raise, not silently return mock."""
    with pytest.raises(ModelPricingNotFoundError):
        get_model_pricing("nonexistent-model", GROQ_PRICING_VERSION)


# ===========================================================================
# 10. Cached-token accounting limitation (Stage 3B.2)
# ===========================================================================


def test_groq_cached_token_accounting_configured() -> None:
    """Stage 3B.2b configures Groq's split uncached ($0.15/M) and cached ($0.075/M) input rates."""
    assert GROQ_GPT_OSS_120B_PRICING.input_rate_micros_per_million == 150_000
    assert GROQ_GPT_OSS_120B_PRICING.cached_input_rate_micros_per_million == 75_000
    assert GROQ_GPT_OSS_120B_PRICING.output_rate_micros_per_million == 600_000
    assert GROQ_GPT_OSS_120B_PRICING.pricing_version == "groq-2026-11"


# ===========================================================================
# 11. Orchestrator pricing fail-closed (no mock fallback)
# ===========================================================================


@pytest.mark.asyncio
async def test_orchestrator_missing_pricing_fails_closed() -> None:
    """
    When get_model_pricing raises (unknown model), the orchestrator must return
    PRE_DISPATCH_FAILURE, NOT silently fall back to MOCK_GPT_4O_MINI_PRICING.
    """
    from unittest.mock import AsyncMock, MagicMock, patch
    import uuid

    from app.services.billing.pricing import ModelPricingNotFoundError
    from app.services.llm.entitlements import (
        InferenceEntitlementMode,
        OrganizationEntitlement,
        TRIAL_ALLOWED_PROVIDERS,
    )
    from app.services.llm.orchestrator import (
        OrchestratorErrorCode,
        orchestrate_assistant_reply,
    )
    from app.schemas.conversation import GenerationStatus

    org_id = uuid.uuid4()
    mock_db = MagicMock()
    mock_db.execute = AsyncMock()

    # Simulate: 1) no existing reply, 2) active OrganizationBillingPeriod
    reply_result = MagicMock()
    reply_result.scalar_one_or_none.return_value = None
    bp_result = MagicMock()
    mock_bp = MagicMock()
    mock_bp.organization_id = org_id
    mock_bp.is_active = True
    mock_bp.is_blocked = False
    bp_result.scalar_one_or_none.return_value = mock_bp
    mock_db.execute.side_effect = [reply_result, bp_result]

    mock_chatbot = MagicMock()
    mock_chatbot.organization_id = org_id

    mock_message = MagicMock()
    mock_message.id = uuid.uuid4()

    allowed_entitlement = OrganizationEntitlement(
        mode=InferenceEntitlementMode.TRIAL_GROQ,
        organization_id=org_id,
        permitted_providers=TRIAL_ALLOWED_PROVIDERS,
        is_trial=True,
    )
    mock_provider = MagicMock()
    mock_provider.provider_name = "groq"
    mock_provider.model_name = "unknown-model-xyz"

    with patch(
        "app.services.llm.orchestrator.settings"
    ) as mock_settings, patch(
        "app.services.llm.orchestrator.resolve_organization_llm_entitlement",
        new=AsyncMock(return_value=allowed_entitlement),
    ), patch(
        "app.services.llm.orchestrator.resolve_provider_for_entitlement",
        return_value=mock_provider,
    ), patch(
        "app.services.llm.orchestrator.get_model_pricing",
        side_effect=ModelPricingNotFoundError("not found"),
    ) as mock_get_pricing:
        mock_settings.environment = "test"
        mock_settings.llm_provider = "groq"
        mock_settings.llm_model = "unknown-model-xyz"

        result = await orchestrate_assistant_reply(
            mock_db,
            chatbot=mock_chatbot,
            conversation_id=uuid.uuid4(),
            visitor_message=mock_message,
            pricing=None,  # Force catalog lookup
        )

    mock_get_pricing.assert_called_once()
    assert result.status == GenerationStatus.failed
    assert result.error_code == OrchestratorErrorCode.PRE_DISPATCH_FAILURE
    assert result.error_code != OrchestratorErrorCode.QUOTA_EXHAUSTED


# ===========================================================================
# 12. Existing mock and disabled provider behavior unchanged
# ===========================================================================


@pytest.mark.asyncio
async def test_mock_provider_still_works_without_api_key() -> None:
    """MockLLMProvider must continue to work with zero configuration."""
    provider = MockLLMProvider(model_name="mock-gpt-4o-mini")
    response = await provider.generate_reply(_DEFAULT_MESSAGES)
    assert isinstance(response, LLMResponse)
    assert response.content
    assert response.model == "mock-gpt-4o-mini"
    # latency_ms and request_id have safe defaults from base.py extension
    assert response.latency_ms == 0
    assert response.request_id is None


@pytest.mark.asyncio
async def test_mock_provider_response_backward_compatible() -> None:
    """LLMResponse extension must be backward-compatible (defaults don't break mock)."""
    provider = MockLLMProvider()
    response = await provider.generate_reply(_DEFAULT_MESSAGES)
    assert hasattr(response, "latency_ms")
    assert hasattr(response, "request_id")
    assert response.latency_ms == 0
    assert response.request_id is None


def test_disabled_provider_raises_config_error() -> None:
    """Disabled provider must raise LLMConfigurationError, not any other exception."""
    set_llm_provider_for_testing(None)
    with patch("app.services.llm.service.settings") as mock_settings:
        mock_settings.llm_provider = "disabled"
        with pytest.raises(LLMConfigurationError, match="disabled"):
            get_llm_provider()
    set_llm_provider_for_testing(None)


# ===========================================================================
# 13. Config validation — groq_api_key required when provider == 'groq'
# ===========================================================================


def test_config_validate_llm_provider_accepts_groq() -> None:
    """The 'groq' string must be accepted by the llm_provider validator."""
    from app.config import Settings
    # Use field_validator logic indirectly via Settings construction
    # We test the validator classmethod directly
    from app.config import Settings
    result = Settings.validate_llm_provider("groq")
    assert result == "groq"


def test_config_validate_llm_provider_rejects_unknown() -> None:
    """An unknown provider must be rejected by the validator."""
    from app.config import Settings
    with pytest.raises(ValueError, match="Unsupported LLM provider"):
        Settings.validate_llm_provider("openai")


def test_config_validate_llm_provider_rejects_legacy_phase1_error() -> None:
    """The old 'Phase 1' message must NOT appear for 'groq' — it's now supported."""
    from app.config import Settings
    # 'groq' must not raise at all
    result = Settings.validate_llm_provider("groq")
    assert result == "groq"


@pytest.mark.asyncio
async def test_groq_reasoning_field_not_mistaken_for_content() -> None:
    """GPT-OSS 'reasoning' metadata must never be mistaken for assistant 'content'."""
    body = _make_success_response(content="Visible user answer")
    body["choices"][0]["message"]["reasoning"] = "Internal chain-of-thought reasoning"
    transport = _mock_transport(body)
    provider = _make_provider(transport=transport)
    response = await provider.generate_reply(_DEFAULT_MESSAGES)
    assert response.content == "Visible user answer"
    assert "Internal chain-of-thought" not in response.content


@pytest.mark.asyncio
async def test_groq_reasoning_only_with_null_content_fails_ambiguous() -> None:
    """If GPT-OSS returns reasoning but content=None, must fail closed (not return reasoning)."""
    body = _make_success_response()
    body["choices"][0]["message"]["content"] = None
    body["choices"][0]["message"]["reasoning"] = "Internal chain-of-thought reasoning"
    transport = _mock_transport(body)
    provider = _make_provider(transport=transport)
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply(_DEFAULT_MESSAGES)
    assert exc_info.value.is_definite_rejection is False


@pytest.mark.asyncio
async def test_groq_cached_tokens_positive_succeeds() -> None:
    """When Groq reports valid 0 < cached_tokens <= prompt_tokens, it is captured in LLMUsage."""
    body = _make_success_response(prompt_tokens=100, completion_tokens=10, total_tokens=110)
    body["usage"]["prompt_tokens_details"] = {"cached_tokens": 50}
    transport = _mock_transport(body)
    provider = _make_provider(transport=transport)
    response = await provider.generate_reply(_DEFAULT_MESSAGES)
    assert response.usage.prompt_tokens == 100
    assert response.usage.cached_prompt_tokens == 50
    assert response.usage.completion_tokens == 10
    assert response.usage.total_tokens == 110


@pytest.mark.asyncio
async def test_groq_cached_tokens_zero_succeeds() -> None:
    """When Groq reports cached_tokens == 0, normal uncached accounting succeeds."""
    body = _make_success_response(prompt_tokens=100, completion_tokens=10, total_tokens=110)
    body["usage"]["prompt_tokens_details"] = {"cached_tokens": 0}
    transport = _mock_transport(body)
    provider = _make_provider(transport=transport)
    response = await provider.generate_reply(_DEFAULT_MESSAGES)
    assert response.usage.prompt_tokens == 100
    assert response.usage.cached_prompt_tokens == 0


@pytest.mark.asyncio
async def test_groq_cached_tokens_equal_to_prompt_tokens_succeeds() -> None:
    """100% cached prompt (cached_tokens == prompt_tokens) is valid."""
    body = _make_success_response(prompt_tokens=100, completion_tokens=10, total_tokens=110)
    body["usage"]["prompt_tokens_details"] = {"cached_tokens": 100}
    transport = _mock_transport(body)
    provider = _make_provider(transport=transport)
    response = await provider.generate_reply(_DEFAULT_MESSAGES)
    assert response.usage.cached_prompt_tokens == 100


@pytest.mark.asyncio
async def test_groq_cached_tokens_missing_or_null_defaults_to_zero() -> None:
    """Missing prompt_tokens_details, missing key, or None cached_tokens defaults to 0."""
    for details in (None, {}, {"cached_tokens": None}):
        body = _make_success_response(prompt_tokens=100, completion_tokens=10, total_tokens=110)
        if details is not None:
            body["usage"]["prompt_tokens_details"] = details
        provider = _make_provider(transport=_mock_transport(body))
        response = await provider.generate_reply(_DEFAULT_MESSAGES)
        assert response.usage.cached_prompt_tokens == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_details",
    [
        "not-a-dict",
        [1, 2, 3],
        {"cached_tokens": -1},
        {"cached_tokens": True},
        {"cached_tokens": False},
        {"cached_tokens": "50"},
        {"cached_tokens": 12.5},
        {"cached_tokens": 101},
    ],
)
async def test_groq_cached_tokens_invalid_fails_closed(bad_details: object) -> None:
    """Malformed details, negative, bool, non-int, or > prompt_tokens must fail closed."""
    body = _make_success_response(prompt_tokens=100, completion_tokens=10, total_tokens=110)
    body["usage"]["prompt_tokens_details"] = bad_details
    provider = _make_provider(transport=_mock_transport(body))
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.generate_reply(_DEFAULT_MESSAGES)
    assert exc_info.value.is_definite_rejection is False


def test_config_groq_api_requires_key_and_valid_model() -> None:
    """API role with llm_provider='groq' must fail closed if key is empty or model unpriced."""
    from app.config import Settings

    with pytest.raises(ValueError, match="GROQ_API_KEY"):
        Settings(
            process_role="api",
            llm_provider="groq",
            llm_model="openai/gpt-oss-120b",
            groq_api_key="",
        )

    with pytest.raises(ValueError, match="No pricing is registered"):
        Settings(
            process_role="api",
            llm_provider="groq",
            llm_model="unregistered-model",
            groq_api_key=_VALID_API_KEY,
        )


def test_config_groq_worker_roles_do_not_require_api_key() -> None:
    """Non-API worker roles must NOT require GROQ_API_KEY."""
    from app.config import Settings

    s = Settings(
        process_role="webhook_worker",
        llm_provider="groq",
        llm_model="openai/gpt-oss-120b",
        groq_api_key="",
    )
    assert s.process_role == "webhook_worker"


@pytest.mark.asyncio
async def test_orchestrator_groq_resolves_groq_pricing_version() -> None:
    """When llm_provider='groq', orchestrator must look up GROQ_PRICING_VERSION."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.services.llm.orchestrator import (
        OrchestratorErrorCode,
        orchestrate_assistant_reply,
    )
    from app.schemas.conversation import GenerationStatus

    mock_db = MagicMock()
    mock_db.execute = AsyncMock()

    no_result = MagicMock()
    no_result.scalar_one_or_none.return_value = None
    mock_db.execute.return_value = no_result

    mock_chatbot = MagicMock()
    mock_chatbot.organization_id = "org-test"
    mock_message = MagicMock()
    mock_message.id = "msg-test"

    with patch("app.services.llm.orchestrator.settings") as mock_settings:
        mock_settings.llm_provider = "groq"
        mock_settings.llm_model = "openai/gpt-oss-120b"

        result = await orchestrate_assistant_reply(
            mock_db,
            chatbot=mock_chatbot,
            conversation_id="conv-test",
            visitor_message=mock_message,
            pricing=None,
        )

    # Should proceed past pricing resolution to billing period lookup (NO_ACTIVE_BILLING_PERIOD),
    # NOT fail at pricing resolution (PRE_DISPATCH_FAILURE).
    assert result.status == GenerationStatus.failed
    assert result.error_code == OrchestratorErrorCode.NO_ACTIVE_BILLING_PERIOD


# ===========================================================================
# 14. Context-budget enforcement against reservation ceiling
# ===========================================================================


def test_context_budget_max_visitor_message_and_max_instructions_fit_groq_ceiling() -> None:
    """Schema-max instructions (5,000 chars) + max visitor message (2,000 chars) fit within 8,000 tokens."""
    from app.services.llm.context import apply_input_token_budget, estimate_prompt_tokens

    instructions = "s" * 5_000
    current = LLMMessage(role="user", content="u" * 2_000)

    bounded_msgs, bounded_sys = apply_input_token_budget(
        messages=[current],
        system_prompt=instructions,
        max_input_tokens=GROQ_GPT_OSS_120B_PRICING.max_input_tokens,
    )

    assert len(bounded_msgs) == 1
    assert bounded_msgs[0].content == current.content
    assert bounded_sys == instructions
    assert estimate_prompt_tokens(bounded_msgs, bounded_sys) <= GROQ_GPT_OSS_120B_PRICING.max_input_tokens


def test_context_budget_drops_oldest_history_and_preserves_current_message() -> None:
    """When 10 large messages exceed 8,000 tokens, oldest turns are dropped and current message is preserved."""
    from app.services.llm.context import apply_input_token_budget, estimate_prompt_tokens

    history = [
        LLMMessage(role="user" if i % 2 == 0 else "assistant", content=f"turn-{i}-" + ("x" * 1_500))
        for i in range(9)
    ]
    current = LLMMessage(role="user", content="current-question-" + ("y" * 1_900))

    bounded_msgs, bounded_sys = apply_input_token_budget(
        messages=[*history, current],
        system_prompt="You are helpful.",
        max_input_tokens=GROQ_GPT_OSS_120B_PRICING.max_input_tokens,
    )

    assert bounded_msgs[-1].content == current.content
    assert len(bounded_msgs) < 10
    # Kept history must be the most recent contiguous suffix
    expected_suffix = history[-(len(bounded_msgs) - 1):]
    assert bounded_msgs[:-1] == expected_suffix
    assert estimate_prompt_tokens(bounded_msgs, bounded_sys) <= GROQ_GPT_OSS_120B_PRICING.max_input_tokens


def test_context_budget_at_exact_reservation_ceiling() -> None:
    """Input exactly equal to max_input_tokens (8,000) must pass without truncation."""
    from app.services.llm.context import (
        MESSAGE_OVERHEAD_TOKENS,
        PROMPT_PRIMING_TOKENS,
        apply_input_token_budget,
        estimate_prompt_tokens,
    )

    # 4 priming + (8 + 4988) sys + (8 + 2992) user = 8000 exact tokens
    instructions = "a" * (5_000 - PROMPT_PRIMING_TOKENS - MESSAGE_OVERHEAD_TOKENS)
    current = LLMMessage(role="user", content="b" * (3_000 - MESSAGE_OVERHEAD_TOKENS))
    assert estimate_prompt_tokens([current], instructions) == 8_000

    bounded_msgs, bounded_sys = apply_input_token_budget(
        messages=[current],
        system_prompt=instructions,
        max_input_tokens=8_000,
    )
    assert bounded_sys == instructions
    assert bounded_msgs == [current]
    assert estimate_prompt_tokens(bounded_msgs, bounded_sys) == 8_000


def test_context_budget_oversized_system_prompt_fails_closed() -> None:
    """An oversized system prompt (>8,000 bytes) must fail closed with ContextBudgetExceededError."""
    from app.services.llm.context import ContextBudgetExceededError, apply_input_token_budget

    oversized_sys = "SECRET_SYS_INSTRUCTION_" + ("z" * 9_000)
    current = LLMMessage(role="user", content="Please help me reset my password.")

    with pytest.raises(ContextBudgetExceededError):
        apply_input_token_budget(
            messages=[current],
            system_prompt=oversized_sys,
            max_input_tokens=GROQ_GPT_OSS_120B_PRICING.max_input_tokens,
        )


def test_context_budget_oversized_current_message_never_silently_truncated() -> None:
    """An oversized 10,000-char current message must fail closed, never silently truncated."""
    from app.services.llm.context import ContextBudgetExceededError, apply_input_token_budget

    oversized_msg = LLMMessage(role="user", content="SECRET_USER_TEXT_" + ("m" * 9_980))

    with pytest.raises(ContextBudgetExceededError):
        apply_input_token_budget(
            messages=[oversized_msg],
            system_prompt="Be concise.",
            max_input_tokens=GROQ_GPT_OSS_120B_PRICING.max_input_tokens,
        )


def test_context_budget_multibyte_utf8_2000_chars_with_long_instructions_fails_closed() -> None:
    """A schema-valid 2,000-char multi-byte message (8,000 bytes) + long instructions must fail closed."""
    from app.services.llm.context import (
        PROVIDER_OVERHEAD_SAFETY_MARGIN_TOKENS,
        ContextBudgetExceededError,
        apply_input_token_budget,
    )

    emoji_msg = LLMMessage(role="user", content="🚀" * 2_000)  # 2,000 chars, 8,000 UTF-8 bytes
    with pytest.raises(ContextBudgetExceededError):
        apply_input_token_budget(
            messages=[emoji_msg],
            system_prompt="s" * 5_000,
            max_input_tokens=GROQ_GPT_OSS_120B_PRICING.max_input_tokens,
            safety_margin_tokens=PROVIDER_OVERHEAD_SAFETY_MARGIN_TOKENS,
        )


def test_context_budget_safety_margin_reserves_headroom_below_pricing_ceiling() -> None:
    """Effective application budget is strictly below max_input_tokens by PROVIDER_OVERHEAD_SAFETY_MARGIN_TOKENS."""
    from app.services.llm.context import (
        MESSAGE_OVERHEAD_TOKENS,
        PROMPT_PRIMING_TOKENS,
        PROVIDER_OVERHEAD_SAFETY_MARGIN_TOKENS,
        ContextBudgetExceededError,
        apply_input_token_budget,
        compute_effective_input_budget,
    )

    effective = compute_effective_input_budget(GROQ_GPT_OSS_120B_PRICING.max_input_tokens)
    assert effective == GROQ_GPT_OSS_120B_PRICING.max_input_tokens - PROVIDER_OVERHEAD_SAFETY_MARGIN_TOKENS
    assert effective == 7_744

    # A message that fits 8,000 without margin (e.g. 7,800 bytes) must be rejected when margin is enforced
    borderline = LLMMessage(role="user", content="x" * (effective - PROMPT_PRIMING_TOKENS - MESSAGE_OVERHEAD_TOKENS + 1))
    with pytest.raises(ContextBudgetExceededError):
        apply_input_token_budget(
            messages=[borderline],
            system_prompt=None,
            max_input_tokens=GROQ_GPT_OSS_120B_PRICING.max_input_tokens,
            safety_margin_tokens=PROVIDER_OVERHEAD_SAFETY_MARGIN_TOKENS,
        )


def test_context_budget_normal_multilingual_and_ascii_requests_succeed() -> None:
    """Normal multilingual and ASCII visitor messages with instructions fit within the safe budget."""
    from app.services.llm.context import (
        PROVIDER_OVERHEAD_SAFETY_MARGIN_TOKENS,
        apply_input_token_budget,
        estimate_prompt_tokens,
    )

    multilingual_msg = LLMMessage(role="user", content="こんにちは、注文状況を教えてください。¡Hola!")
    bounded_msgs, bounded_sys = apply_input_token_budget(
        messages=[multilingual_msg],
        system_prompt="You are a helpful multilingual support assistant.",
        max_input_tokens=GROQ_GPT_OSS_120B_PRICING.max_input_tokens,
        safety_margin_tokens=PROVIDER_OVERHEAD_SAFETY_MARGIN_TOKENS,
    )
    assert bounded_msgs == [multilingual_msg]
    assert estimate_prompt_tokens(bounded_msgs, bounded_sys) <= 7_744


def test_context_budget_is_deterministic() -> None:
    """Repeated calls with identical inputs must yield identical bounded messages and system prompt."""
    from app.services.llm.context import apply_input_token_budget

    msgs = [LLMMessage(role="user", content=f"msg-{i}-" + ("q" * 2_000)) for i in range(6)]
    res1 = apply_input_token_budget(messages=msgs, system_prompt="s" * 3_000, max_input_tokens=8_000)
    res2 = apply_input_token_budget(messages=msgs, system_prompt="s" * 3_000, max_input_tokens=8_000)
    assert res1 == res2


def test_context_budget_rejects_impossibly_small_ceiling() -> None:
    """Budget smaller than framing overhead must fail closed with ValueError."""
    from app.services.llm.context import apply_input_token_budget

    with pytest.raises(ValueError, match="too small"):
        apply_input_token_budget(
            messages=[LLMMessage(role="user", content="hi")],
            system_prompt=None,
            max_input_tokens=5,
        )


@pytest.mark.asyncio
async def test_build_conversation_context_with_max_input_tokens_preserves_order_and_bounds() -> None:
    """build_conversation_context with max_input_tokens preserves chronological order and bounds total."""
    import uuid
    from unittest.mock import AsyncMock, MagicMock
    from app.models.conversation import Message, MessageSenderType
    from app.services.llm.context import build_conversation_context, estimate_prompt_tokens

    bot = MagicMock()
    bot.instructions = "System instructions"
    conv_id = uuid.uuid4()

    # DB returns newest-first (order_by created_at.desc())
    db_history = [
        Message(id=uuid.uuid4(), conversation_id=conv_id, sender_type=MessageSenderType.assistant, content="r2-" + "a" * 3_000),
        Message(id=uuid.uuid4(), conversation_id=conv_id, sender_type=MessageSenderType.visitor, content="q2-" + "b" * 3_000),
        Message(id=uuid.uuid4(), conversation_id=conv_id, sender_type=MessageSenderType.visitor, content="q1-" + "c" * 3_000),
    ]
    current = Message(id=uuid.uuid4(), conversation_id=conv_id, sender_type=MessageSenderType.visitor, content="now-" + "d" * 1_500)

    mock_scalars = MagicMock()
    mock_scalars.all.return_value = db_history
    mock_result = MagicMock()
    mock_result.scalars.return_value = mock_scalars
    mock_db = MagicMock()
    mock_db.execute = AsyncMock(return_value=mock_result)

    ctx = await build_conversation_context(
        db=mock_db,
        chatbot=bot,
        conversation_id=conv_id,
        current_message=current,
        max_context_messages=10,
        max_input_tokens=8_000,
    )

    assert ctx[-1].content == current.content
    assert estimate_prompt_tokens(ctx, bot.instructions) <= 8_000
    # Oldest q1 should be dropped while newer q2, r2 fit or only r2 fits, in chronological order
    assert ctx[0].content.startswith(("q2-", "r2-"))


@pytest.mark.asyncio
async def test_orchestrator_caps_output_tokens_and_enforces_input_budget() -> None:
    """Orchestrator must cap max_tokens to pricing.max_output_tokens and bound input to max_input_tokens."""
    import uuid
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.models.billing import OrganizationBillingPeriod
    from app.models.conversation import Message, MessageSenderType
    from app.schemas.conversation import GenerationStatus
    from app.services.billing.accounting import ReservationResult, SettlementResult
    from app.services.llm.context import estimate_prompt_tokens
    from app.services.llm.orchestrator import orchestrate_assistant_reply

    org_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    bot = MagicMock()
    bot.organization_id = org_id
    bot.instructions = "s" * 5_000

    visitor_msg = Message(
        id=uuid.uuid4(),
        conversation_id=conv_id,
        sender_type=MessageSenderType.visitor,
        content="u" * 2_000,
    )
    bp = MagicMock(spec=OrganizationBillingPeriod)
    bp.id = uuid.uuid4()

    captured_calls: list[dict[str, Any]] = []

    class CapturingProvider:
        async def generate_reply(self, messages, system_prompt=None, temperature=0.7, max_tokens=1000, timeout_seconds=10.0):
            captured_calls.append({
                "messages": messages,
                "system_prompt": system_prompt,
                "max_tokens": max_tokens,
            })
            return LLMResponse(
                content="ok",
                model=_VALID_MODEL,
                usage={"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105},
            )

    res_none = MagicMock()
    res_none.scalar_one_or_none.return_value = None
    res_bp = MagicMock()
    res_bp.scalar_one_or_none.return_value = bp
    res_active = MagicMock()
    fake_reservation = MagicMock()
    fake_reservation.id = uuid.uuid4()
    res_active.scalar_one_or_none.return_value = fake_reservation

    mock_db = MagicMock()
    mock_db.add = MagicMock()
    mock_db.flush = AsyncMock()
    mock_db.commit = AsyncMock()
    mock_db.refresh = AsyncMock()
    mock_db.execute = AsyncMock(side_effect=[
        res_none,   # existing reply
        res_bp,     # billing period
        res_none,   # existing task
        res_active, # active reservation check
        MagicMock(scalar=MagicMock(return_value=0)),  # max attempt number
        res_none,   # task2 refresh
        res_none,   # attempt2 refresh
        res_active, # settlement active reservation
    ])

    oversized_history = [
        LLMMessage(role="user", content="h" * 3_000),
        LLMMessage(role="assistant", content="a" * 3_000),
        LLMMessage(role="user", content=visitor_msg.content),
    ]

    with patch("app.services.llm.orchestrator.settings") as mock_settings, \
         patch("app.services.llm.orchestrator.build_conversation_context", new=AsyncMock(return_value=oversized_history)), \
         patch("app.services.llm.orchestrator.settle_reservation", new=AsyncMock(return_value=SettlementResult(success=True))):
        mock_settings.llm_provider = "groq"
        mock_settings.llm_model = "openai/gpt-oss-120b"
        mock_settings.llm_max_context_messages = 10
        mock_settings.llm_temperature = 0.7
        mock_settings.llm_max_output_tokens = 9_999  # Exceeds 1,500 ceiling!
        mock_settings.llm_timeout_seconds = 10.0

        result = await orchestrate_assistant_reply(
            mock_db,
            chatbot=bot,
            conversation_id=conv_id,
            visitor_message=visitor_msg,
            pricing=GROQ_GPT_OSS_120B_PRICING,
            provider=CapturingProvider(),  # type: ignore[arg-type]
        )

    assert result.status == GenerationStatus.completed
    assert len(captured_calls) == 1
    call = captured_calls[0]
    assert call["max_tokens"] == GROQ_GPT_OSS_120B_PRICING.max_output_tokens
    assert estimate_prompt_tokens(call["messages"], call["system_prompt"]) <= GROQ_GPT_OSS_120B_PRICING.max_input_tokens


@pytest.mark.asyncio
async def test_public_endpoint_oversized_multibyte_visitor_message_rejected_safely_preserving_persistence() -> None:
    """End-to-end: 2,000-char multi-byte visitor message + long instructions is saved intact,
    rejected pre-dispatch with safe visitor error, zero provider calls, zero attempts, zero reservations."""
    from unittest.mock import AsyncMock, patch
    from fastapi import Response
    from tests.test_public_chat_orchestration import (
        _create_test_environment,
        _make_dummy_request,
    )
    from app.api.public_chatbots import create_visitor_message
    from app.models.billing import ReservationStatus
    from app.schemas.conversation import GenerationStatus, VisitorMessageCreate
    from app.services.llm.entitlements import (
        InferenceEntitlementMode,
        OrganizationEntitlement,
        TRIAL_ALLOWED_PROVIDERS,
    )

    bot, conv, bp, db, v_session = _create_test_environment()
    bot.instructions = "s" * 5_000
    original_content = "🚀" * 2_000  # Schema-valid 2,000 chars, 8,000 UTF-8 bytes
    body = VisitorMessageCreate(content=original_content)
    req = _make_dummy_request()
    resp = Response()

    provider_called = False

    class NeverCalledProvider:
        provider_name = "groq"
        model_name = "openai/gpt-oss-120b"

        async def generate_reply(self, *args, **kwargs):
            nonlocal provider_called
            provider_called = True
            raise AssertionError("Provider must not be called")

    allowed_entitlement = OrganizationEntitlement(
        mode=InferenceEntitlementMode.TRIAL_GROQ,
        organization_id=bot.organization_id,
        permitted_providers=TRIAL_ALLOWED_PROVIDERS,
        is_trial=True,
    )

    with patch("app.api.public_chatbots.settings") as pub_settings, \
         patch("app.services.llm.orchestrator.settings") as orch_settings, \
         patch(
             "app.services.llm.orchestrator.resolve_organization_llm_entitlement",
             new=AsyncMock(return_value=allowed_entitlement),
         ), \
         patch(
             "app.services.llm.orchestrator.resolve_provider_for_entitlement",
             return_value=NeverCalledProvider(),
         ), \
         patch("app.services.llm.orchestrator.get_llm_provider", return_value=NeverCalledProvider()):
        pub_settings.environment = "test"
        pub_settings.llm_provider = "groq"
        pub_settings.rate_limit_message_create_per_visitor_minute = 100
        pub_settings.rate_limit_message_create_per_ip_minute = 100
        orch_settings.environment = "test"
        orch_settings.llm_provider = "groq"
        orch_settings.llm_model = "openai/gpt-oss-120b"
        orch_settings.llm_max_context_messages = 10
        orch_settings.llm_temperature = 0.7
        orch_settings.llm_max_output_tokens = 1000
        orch_settings.llm_timeout_seconds = 10.0

        res = await create_visitor_message(
            bot_id=bot.id,
            conversation_id=conv.id,
            body=body,
            request=req,
            response=resp,
            db=db,
            session=v_session,
        )

    assert res.generation_status == GenerationStatus.failed
    assert res.assistant_reply is None
    assert res.assistant_message is None
    assert "exceeds the supported context size" in (res.generation_error or "")
    assert "shorten your message" in (res.generation_error or "")
    # No internal details leaked
    for forbidden in ("8000", "7744", "groq", "openai/gpt-oss-120b", "micro"):
        assert forbidden not in (res.generation_error or "").lower()

    # Original message persisted byte-for-byte intact
    assert res.message.content == original_content
    persisted_msgs = [m for m in db.messages.values() if m.id == res.message.id]
    assert len(persisted_msgs) == 1
    assert persisted_msgs[0].content == original_content

    # Zero provider calls, zero attempts (no failed/ambiguous attempt), zero reservations
    assert provider_called is False
    assert len(db.attempts) == 0
    assert len(db.reservations) == 0
    assert bp.tokens_reserved == 0


@pytest.mark.asyncio
async def test_e2e_orchestrator_to_groq_provider_serialized_json_body() -> None:
    """End-to-end: orchestrate_assistant_reply -> GroqProvider -> httpx.MockTransport
    verifies exact serialized JSON payload, bounded history, preserved current message,
    model ID, max_tokens ceiling, and endpoint URL with zero real network calls."""
    import uuid
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.models.billing import OrganizationBillingPeriod
    from app.models.conversation import Message, MessageSenderType
    from app.schemas.conversation import GenerationStatus
    from app.services.billing.accounting import SettlementResult
    from app.services.llm.context import (
        PROVIDER_OVERHEAD_SAFETY_MARGIN_TOKENS,
        estimate_prompt_tokens,
    )
    from app.services.llm.orchestrator import orchestrate_assistant_reply

    org_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    bot = MagicMock()
    bot.organization_id = org_id
    bot.instructions = "System policy: be accurate and concise."

    visitor_content = "Current visitor question: where is my order #12345?"
    visitor_msg = Message(
        id=uuid.uuid4(),
        conversation_id=conv_id,
        sender_type=MessageSenderType.visitor,
        content=visitor_content,
    )
    bp = MagicMock(spec=OrganizationBillingPeriod)
    bp.id = uuid.uuid4()

    captured_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(
            200,
            content=json.dumps(_make_success_response(content="Your order #12345 is in transit.")).encode(),
        )

    groq_provider = GroqProvider(
        api_key=_VALID_API_KEY,
        model_name=_VALID_MODEL,
        transport=httpx.MockTransport(handler),
    )

    res_none = MagicMock()
    res_none.scalar_one_or_none.return_value = None
    res_bp = MagicMock()
    res_bp.scalar_one_or_none.return_value = bp
    res_active = MagicMock()
    fake_reservation = MagicMock()
    fake_reservation.id = uuid.uuid4()
    res_active.scalar_one_or_none.return_value = fake_reservation

    mock_db = MagicMock()
    mock_db.add = MagicMock()
    mock_db.flush = AsyncMock()
    mock_db.commit = AsyncMock()
    mock_db.refresh = AsyncMock()
    mock_db.execute = AsyncMock(side_effect=[
        res_none,
        res_bp,
        res_none,
        res_active,
        MagicMock(scalar=MagicMock(return_value=0)),
        res_none,
        res_none,
        res_active,
    ])

    # History exceeds 7,744 effective budget so older turns must be dropped, keeping recent + current
    oversized_history = [
        LLMMessage(role="user", content="OLD_TURN_" + ("a" * 3_500)),
        LLMMessage(role="assistant", content="OLD_REPLY_" + ("b" * 6_000)),
        LLMMessage(role="user", content="RECENT_TURN_" + ("c" * 2_000)),
        LLMMessage(role="user", content=visitor_content),
    ]

    with patch("app.services.llm.orchestrator.settings") as mock_settings, \
         patch("app.services.llm.orchestrator.build_conversation_context", new=AsyncMock(return_value=oversized_history)), \
         patch("app.services.llm.orchestrator.settle_reservation", new=AsyncMock(return_value=SettlementResult(success=True))):
        mock_settings.llm_provider = "groq"
        mock_settings.llm_model = _VALID_MODEL
        mock_settings.llm_max_context_messages = 10
        mock_settings.llm_temperature = 0.5
        mock_settings.llm_max_output_tokens = 9_999  # Exceeds 1,500 ceiling
        mock_settings.llm_timeout_seconds = 10.0

        result = await orchestrate_assistant_reply(
            mock_db,
            chatbot=bot,
            conversation_id=conv_id,
            visitor_message=visitor_msg,
            pricing=GROQ_GPT_OSS_120B_PRICING,
            provider=groq_provider,
        )

    assert result.status == GenerationStatus.completed
    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert str(req.url) == GROQ_CHAT_COMPLETIONS_URL

    payload = json.loads(req.content)
    assert payload["model"] == "openai/gpt-oss-120b"
    assert payload["max_tokens"] == GROQ_GPT_OSS_120B_PRICING.max_output_tokens
    assert payload["temperature"] == 0.5

    sent_messages = payload["messages"]
    # First message is exact bounded system prompt
    assert sent_messages[0] == {"role": "system", "content": bot.instructions}
    # Last message is the exact, un-truncated current visitor message
    assert sent_messages[-1] == {"role": "user", "content": visitor_content}
    # Older turns were excluded; recent turn fit
    contents = [m["content"] for m in sent_messages]
    assert not any(c.startswith("OLD_TURN_") for c in contents)
    assert not any(c.startswith("OLD_REPLY_") for c in contents)
    assert any(c.startswith("RECENT_TURN_") for c in contents)

    # Total serialized prompt stays within reduced effective budget (8,000 - 256 = 7,744)
    non_sys_msgs = [LLMMessage(role=m["role"], content=m["content"]) for m in sent_messages[1:]]
    assert estimate_prompt_tokens(non_sys_msgs, sent_messages[0]["content"]) <= (
        GROQ_GPT_OSS_120B_PRICING.max_input_tokens - PROVIDER_OVERHEAD_SAFETY_MARGIN_TOKENS
    )
