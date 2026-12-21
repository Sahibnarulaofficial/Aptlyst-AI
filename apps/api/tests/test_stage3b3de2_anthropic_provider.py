"""Mocked offline tests for Stage 3B.3-D-E.2 Anthropic Claude BYOK adapter and validator.

Zero live network calls. Uses httpx.MockTransport exclusively.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx
from pydantic import SecretStr
import pytest

from app.services.llm import (
    AnthropicKeyValidator,
    AnthropicProvider,
    register_anthropic_validator,
)
from app.services.llm.anthropic import (
    ANTHROPIC_MESSAGES_URL,
    ANTHROPIC_MODELS_URL,
    ANTHROPIC_VERSION,
)
from app.services.llm.base import LLMConfigurationError, LLMMessage
from app.services.llm.byok_validator import BYOKValidationStatus, BYOKValidatorRegistry
from app.services.llm.http_transport import (
    ClassifiedProviderError,
    ProviderErrorCategory,
)

FAKE_KEY = "sk-ant-test-secret-0123456789abcdef"


def _valid_message_response(
    *,
    usage: dict[str, Any] | None = None,
    content: list[Any] | None = None,
    stop_reason: str = "end_turn",
    model: str = "claude-sonnet-4-test",
    msg_id: str = "msg_01TestResp",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content if content is not None else [{"type": "text", "text": "Hello from Claude!"}],
        "stop_reason": stop_reason,
        "usage": usage if usage is not None else {"input_tokens": 100, "output_tokens": 25},
    }
    if extra:
        body.update(extra)
    return body


def _make_transport(handler):
    return httpx.MockTransport(handler)


# =============================================================================
# 1. Provider Request & Configuration Tests
# =============================================================================


@pytest.mark.asyncio
async def test_anthropic_request_url_headers_and_body_mapping() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json=_valid_message_response(),
            headers={"request-id": "req_hdr_123"},
        )

    provider = AnthropicProvider(
        api_key=FAKE_KEY,
        model_name="claude-sonnet-4-20250514",
        transport=_make_transport(handler),
    )
    assert provider.provider_name == "claude"
    assert FAKE_KEY not in repr(provider)

    resp = await provider.generate_reply(
        messages=[
            LLMMessage(role="system", content="Inline system rule."),
            LLMMessage(role="user", content="Hi"),
            LLMMessage(role="assistant", content="Hello!"),
            LLMMessage(role="user", content="How are you?"),
        ],
        system_prompt="Top-level system rule.",
        temperature=0.3,
        max_tokens=512,
    )

    assert len(captured) == 1
    req = captured[0]
    assert req.method == "POST"
    assert str(req.url) == ANTHROPIC_MESSAGES_URL
    assert req.url.host == "api.anthropic.com"
    assert req.url.query == b""
    assert req.headers["x-api-key"] == FAKE_KEY
    assert req.headers["anthropic-version"] == ANTHROPIC_VERSION
    assert req.headers["content-type"] == "application/json"
    assert "authorization" not in req.headers

    payload = json.loads(req.content.decode("utf-8"))
    assert payload == {
        "model": "claude-sonnet-4-20250514",
        "system": "Top-level system rule.\n\nInline system rule.",
        "messages": [
            {"role": "user", "content": "Hi"},
            {"role": "assistant", "content": "Hello!"},
            {"role": "user", "content": "How are you?"},
        ],
        "max_tokens": 512,
        "temperature": 0.3,
    }

    assert resp.content == "Hello from Claude!"
    assert resp.model == "claude-sonnet-4-test"
    assert resp.finish_reason == "end_turn"
    assert resp.request_id == "req_hdr_123"


def test_anthropic_init_validation_rejects_empty_or_unsafe_inputs() -> None:
    with pytest.raises(LLMConfigurationError):
        AnthropicProvider(api_key="", model_name="claude-sonnet-4")
    with pytest.raises(LLMConfigurationError):
        AnthropicProvider(api_key="   ", model_name="claude-sonnet-4")
    with pytest.raises(LLMConfigurationError):
        AnthropicProvider(api_key=FAKE_KEY, model_name="")
    with pytest.raises(LLMConfigurationError):
        AnthropicProvider(api_key=FAKE_KEY, model_name="claude/../evil?key=1")


@pytest.mark.asyncio
async def test_anthropic_rejects_unsupported_role_and_empty_non_system_messages() -> None:
    provider = AnthropicProvider(
        api_key=FAKE_KEY,
        model_name="claude-sonnet-4",
        transport=_make_transport(lambda r: (_ for _ in ()).throw(AssertionError("must not send"))),
    )

    class _BadMsg:
        role = "tool"
        content = "x"

    with pytest.raises(LLMConfigurationError, match="Unsupported message role"):
        await provider.generate_reply(messages=[_BadMsg()])  # type: ignore[list-item]

    with pytest.raises(LLMConfigurationError, match="at least one non-system"):
        await provider.generate_reply(messages=[LLMMessage(role="system", content="Only system")])


# =============================================================================
# 2. Usage Parsing & Cache TTL Accounting Tests
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "usage_payload,expected",
    [
        # Ordinary input only (cache fields omitted -> zero defaults)
        (
            {"input_tokens": 120, "output_tokens": 30},
            (120, 30, 150, 0, 0, 0),
        ),
        # Cache reads only
        (
            {
                "input_tokens": 100,
                "output_tokens": 20,
                "cache_read_input_tokens": 400,
                "cache_creation_input_tokens": 0,
            },
            (500, 20, 520, 400, 0, 0),
        ),
        # 5-minute cache writes only
        (
            {
                "input_tokens": 50,
                "output_tokens": 10,
                "cache_creation_input_tokens": 200,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 200,
                    "ephemeral_1h_input_tokens": 0,
                },
            },
            (250, 10, 260, 0, 200, 0),
        ),
        # 1-hour cache writes only
        (
            {
                "input_tokens": 50,
                "output_tokens": 10,
                "cache_creation_input_tokens": 300,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 0,
                    "ephemeral_1h_input_tokens": 300,
                },
            },
            (350, 10, 360, 0, 0, 300),
        ),
        # Combined cache reads + 5m + 1h writes
        (
            {
                "input_tokens": 100,
                "output_tokens": 40,
                "cache_read_input_tokens": 500,
                "cache_creation_input_tokens": 400,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 250,
                    "ephemeral_1h_input_tokens": 150,
                },
            },
            (1000, 40, 1040, 500, 250, 150),
        ),
        # Zero aggregate with absent breakdown
        (
            {
                "input_tokens": 80,
                "output_tokens": 15,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            },
            (80, 15, 95, 0, 0, 0),
        ),
    ],
)
async def test_anthropic_usage_mapping_and_ttl_breakdown(
    usage_payload: dict[str, Any],
    expected: tuple[int, int, int, int, int, int],
) -> None:
    provider = AnthropicProvider(
        api_key=FAKE_KEY,
        model_name="claude-sonnet-4",
        transport=_make_transport(
            lambda r: httpx.Response(200, json=_valid_message_response(usage=usage_payload))
        ),
    )
    resp = await provider.generate_reply(messages=[LLMMessage(role="user", content="Hello")])
    u = resp.usage
    assert (
        u.prompt_tokens,
        u.completion_tokens,
        u.total_tokens,
        u.cached_prompt_tokens,
        u.cache_creation_5m_prompt_tokens,
        u.cache_creation_1h_prompt_tokens,
    ) == expected


# =============================================================================
# 3. Malformed & Refusal Response Tests
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_body",
    [
        # Missing usage
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-4",
            "content": [{"type": "text", "text": "hi"}],
            "stop_reason": "end_turn",
        },
        # Missing input_tokens / output_tokens
        _valid_message_response(usage={"output_tokens": 10}),
        _valid_message_response(usage={"input_tokens": 10}),
        # Negative token counts
        _valid_message_response(usage={"input_tokens": -1, "output_tokens": 10}),
        _valid_message_response(usage={"input_tokens": 10, "output_tokens": -5}),
        _valid_message_response(
            usage={"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": -1}
        ),
        _valid_message_response(
            usage={"input_tokens": 10, "output_tokens": 5, "cache_creation_input_tokens": -1}
        ),
        # Booleans, strings, floats
        _valid_message_response(usage={"input_tokens": True, "output_tokens": 10}),
        _valid_message_response(usage={"input_tokens": 10, "output_tokens": False}),
        _valid_message_response(usage={"input_tokens": "10", "output_tokens": 5}),
        _valid_message_response(usage={"input_tokens": 10.5, "output_tokens": 5}),
        # Positive aggregate cache_creation without breakdown
        _valid_message_response(
            usage={"input_tokens": 10, "output_tokens": 5, "cache_creation_input_tokens": 100}
        ),
        # Malformed cache_creation object
        _valid_message_response(
            usage={
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_creation_input_tokens": 100,
                "cache_creation": "bad",
            }
        ),
        # Missing TTL key
        _valid_message_response(
            usage={
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_creation_input_tokens": 100,
                "cache_creation": {"ephemeral_5m_input_tokens": 100},
            }
        ),
        # Mismatched sum
        _valid_message_response(
            usage={
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_creation_input_tokens": 100,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 60,
                    "ephemeral_1h_input_tokens": 39,
                },
            }
        ),
        # Negative TTL value
        _valid_message_response(
            usage={
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_creation_input_tokens": 100,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 101,
                    "ephemeral_1h_input_tokens": -1,
                },
            }
        ),
        # Zero aggregate with non-zero TTL breakdown
        _valid_message_response(
            usage={
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_creation_input_tokens": 0,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 5,
                    "ephemeral_1h_input_tokens": 0,
                },
            }
        ),
        # Missing id / model / content / stop_reason
        _valid_message_response(msg_id=""),
        _valid_message_response(model=""),
        _valid_message_response(content=[]),
        _valid_message_response(stop_reason=""),
        # Non-text content block only
        _valid_message_response(content=[{"type": "tool_use", "id": "t1"}]),
        # Contradictory envelope type/role
        _valid_message_response(extra={"type": "error"}),
        _valid_message_response(extra={"role": "user"}),
    ],
)
async def test_anthropic_malformed_responses_fail_closed_as_ambiguous(
    bad_body: dict[str, Any],
) -> None:
    provider = AnthropicProvider(
        api_key=FAKE_KEY,
        model_name="claude-sonnet-4",
        transport=_make_transport(lambda r: httpx.Response(200, json=bad_body)),
    )
    with pytest.raises(ClassifiedProviderError) as exc_info:
        await provider.generate_reply(messages=[LLMMessage(role="user", content="Hello")])
    err = exc_info.value
    assert err.category == ProviderErrorCategory.MALFORMED_RESPONSE
    assert err.status_code == 200
    assert err.is_definite_rejection is False
    assert FAKE_KEY not in str(err)


@pytest.mark.asyncio
async def test_anthropic_refusal_stop_reason_raises_sanitized_error() -> None:
    provider = AnthropicProvider(
        api_key=FAKE_KEY,
        model_name="claude-sonnet-4",
        transport=_make_transport(
            lambda r: httpx.Response(200, json=_valid_message_response(stop_reason="refusal"))
        ),
    )
    with pytest.raises(ClassifiedProviderError) as exc_info:
        await provider.generate_reply(messages=[LLMMessage(role="user", content="Hello")])
    err = exc_info.value
    assert err.category == ProviderErrorCategory.INVALID_REQUEST
    assert err.status_code == 200
    assert err.is_definite_rejection is False
    assert FAKE_KEY not in str(err)


# =============================================================================
# 4. Validator & Registry Tests
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status_code,json_body,expected_status",
    [
        (200, {"data": [{"id": "claude-sonnet-4"}]}, BYOKValidationStatus.VALID),
        (200, {"unexpected": []}, BYOKValidationStatus.PROVIDER_UNAVAILABLE),
        (401, {"error": {"message": f"bad {FAKE_KEY}"}}, BYOKValidationStatus.INVALID),
        (403, {"error": {"message": "forbidden"}}, BYOKValidationStatus.INVALID),
        (429, {"error": {"message": "rate limited"}}, BYOKValidationStatus.RATE_LIMITED),
        (500, {"error": {"message": "server error"}}, BYOKValidationStatus.PROVIDER_UNAVAILABLE),
    ],
)
async def test_anthropic_key_validator_statuses_and_no_secret_leak(
    status_code: int,
    json_body: dict[str, Any],
    expected_status: BYOKValidationStatus,
) -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(status_code, json=json_body)

    registry = BYOKValidatorRegistry()
    register_anthropic_validator(registry, transport=_make_transport(handler))
    assert isinstance(registry.get("claude"), AnthropicKeyValidator)

    result = await registry.validate_key(provider="claude", api_key=SecretStr(FAKE_KEY))
    assert result.status == expected_status
    assert FAKE_KEY not in result.message
    assert len(captured) == 1
    req = captured[0]
    assert req.method == "GET"
    assert str(req.url) == ANTHROPIC_MODELS_URL
    assert req.url.query == b""
    assert req.headers["x-api-key"] == FAKE_KEY
    assert req.headers["anthropic-version"] == ANTHROPIC_VERSION


@pytest.mark.asyncio
async def test_anthropic_validator_rejects_empty_key_and_handles_redirect_or_timeout() -> None:
    # Empty key makes zero HTTP requests
    validator_empty = AnthropicKeyValidator(
        transport=_make_transport(lambda r: (_ for _ in ()).throw(AssertionError("must not call")))
    )
    res_empty = await validator_empty.validate_key(provider="claude", api_key=SecretStr("   "))
    assert res_empty.status == BYOKValidationStatus.INVALID

    # Redirect is NOT followed (follow_redirects=False) -> treated as unavailable
    calls = 0

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(302, headers={"location": "https://evil.example/steal"})

    validator_redir = AnthropicKeyValidator(transport=_make_transport(redirect_handler))
    res_redir = await validator_redir.validate_key(provider="claude", api_key=SecretStr(FAKE_KEY))
    assert res_redir.status == BYOKValidationStatus.PROVIDER_UNAVAILABLE
    assert calls == 1

    # Timeout handled cleanly
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    validator_timeout = AnthropicKeyValidator(transport=_make_transport(timeout_handler))
    res_timeout = await validator_timeout.validate_key(provider="claude", api_key=SecretStr(FAKE_KEY))
    assert res_timeout.status == BYOKValidationStatus.TIMEOUT


# =============================================================================
# 5. Security & Transport Invariant Tests
# =============================================================================


@pytest.mark.asyncio
async def test_anthropic_cancellation_propagates_and_no_retries_or_key_leak(caplog) -> None:
    calls = 0

    def cancel_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise asyncio.CancelledError()

    provider = AnthropicProvider(
        api_key=FAKE_KEY,
        model_name="claude-sonnet-4",
        transport=_make_transport(cancel_handler),
    )
    with pytest.raises(asyncio.CancelledError):
        await provider.generate_reply(messages=[LLMMessage(role="user", content="Cancel me")])
    assert calls == 1

    # HTTP 500 -> single call (no retries), sanitized message, zero key leakage in logs/exception
    calls_500 = 0

    def err_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls_500
        calls_500 += 1
        return httpx.Response(500, json={"error": {"message": f"oops {FAKE_KEY}"}})

    provider_500 = AnthropicProvider(
        api_key=FAKE_KEY,
        model_name="claude-sonnet-4",
        transport=_make_transport(err_handler),
    )
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ClassifiedProviderError) as exc_info:
            await provider_500.generate_reply(messages=[LLMMessage(role="user", content="Boom")])
    assert calls_500 == 1
    assert exc_info.value.category == ProviderErrorCategory.SERVER_ERROR
    assert exc_info.value.is_definite_rejection is False
    assert FAKE_KEY not in str(exc_info.value)
    assert FAKE_KEY not in caplog.text


# =============================================================================
# 6. Strict Content Block Handling Tests (Stage 3B.3-D-E.2-R1)
# =============================================================================


@pytest.mark.asyncio
async def test_anthropic_multiple_valid_text_blocks_concatenated() -> None:
    provider = AnthropicProvider(
        api_key=FAKE_KEY,
        model_name="claude-sonnet-4",
        transport=_make_transport(
            lambda r: httpx.Response(
                200,
                json=_valid_message_response(
                    content=[
                        {"type": "text", "text": "Hello "},
                        {"type": "text", "text": "world!"},
                    ]
                ),
                headers={"request-id": "req_multi_text"},
            )
        ),
    )
    resp = await provider.generate_reply(messages=[LLMMessage(role="user", content="Hi")])
    assert resp.content == "Hello world!"
    assert resp.request_id == "req_multi_text"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_content",
    [
        # Text mixed with tool_use block
        [
            {"type": "text", "text": "Let me check."},
            {"type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {"secret": FAKE_KEY}},
        ],
        # Text mixed with thinking block
        [
            {"type": "thinking", "thinking": f"internal {FAKE_KEY}"},
            {"type": "text", "text": "Final answer."},
        ],
        # Unsupported block only
        [{"type": "tool_use", "id": "toolu_2", "name": "calc", "input": {}}],
        # Unknown block type
        [{"type": "mystery_block", "data": f"raw {FAKE_KEY}"}],
        # Non-object block
        ["plain string block"],
        # Missing text field
        [{"type": "text"}],
        # Non-string text field
        [{"type": "text", "text": 12345}],
        # Empty content list
        [],
        # Missing block type
        [{"text": "untyped block"}],
    ],
)
async def test_anthropic_rejects_unsupported_mixed_and_malformed_content_blocks(
    bad_content: list[Any],
) -> None:
    provider = AnthropicProvider(
        api_key=FAKE_KEY,
        model_name="claude-sonnet-4",
        transport=_make_transport(
            lambda r: httpx.Response(
                200,
                json=_valid_message_response(content=bad_content),
                headers={"request-id": "req_content_err_42"},
            )
        ),
    )
    with pytest.raises(ClassifiedProviderError) as exc_info:
        await provider.generate_reply(messages=[LLMMessage(role="user", content="Hello")])
    err = exc_info.value
    assert err.category == ProviderErrorCategory.MALFORMED_RESPONSE
    assert err.status_code == 200
    assert err.is_definite_rejection is False
    assert err.request_id == "req_content_err_42"
    assert isinstance(err.latency_ms, int)
    assert err.latency_ms >= 0
    assert FAKE_KEY not in str(err)
    assert "Let me check." not in str(err)
    assert "Final answer." not in str(err)
    assert "mystery_block" not in str(err)


# =============================================================================
# 7. Empty & Whitespace-Only Text Block Hardening (Stage 3B.3-D-E.2-R2)
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_content",
    [
        # Empty text block
        [{"type": "text", "text": ""}],
        # Whitespace-only text block
        [{"type": "text", "text": "   "}],
        # Tabs and newlines only
        [{"type": "text", "text": "\t\n\r\n  "}],
        # Multiple text blocks where one is empty
        [{"type": "text", "text": "Hello"}, {"type": "text", "text": ""}],
    ],
)
async def test_anthropic_rejects_empty_and_whitespace_only_text_blocks(
    bad_content: list[Any],
) -> None:
    provider = AnthropicProvider(
        api_key=FAKE_KEY,
        model_name="claude-sonnet-4",
        transport=_make_transport(
            lambda r: httpx.Response(
                200,
                json=_valid_message_response(content=bad_content),
                headers={"request-id": "req_empty_text_99"},
            )
        ),
    )
    with pytest.raises(ClassifiedProviderError) as exc_info:
        await provider.generate_reply(messages=[LLMMessage(role="user", content="Hello")])
    err = exc_info.value
    assert err.category == ProviderErrorCategory.MALFORMED_RESPONSE
    assert err.status_code == 200
    assert err.is_definite_rejection is False
    assert err.request_id == "req_empty_text_99"
    assert isinstance(err.latency_ms, int)
    assert err.latency_ms >= 0
    assert FAKE_KEY not in str(err)
    assert "Hello" not in str(err)


@pytest.mark.asyncio
async def test_anthropic_preserves_leading_and_trailing_whitespace_on_valid_text() -> None:
    original = "  Hello world!\n  "
    provider = AnthropicProvider(
        api_key=FAKE_KEY,
        model_name="claude-sonnet-4",
        transport=_make_transport(
            lambda r: httpx.Response(
                200,
                json=_valid_message_response(content=[{"type": "text", "text": original}]),
                headers={"request-id": "req_ws_preserve"},
            )
        ),
    )
    resp = await provider.generate_reply(messages=[LLMMessage(role="user", content="Hi")])
    assert resp.content == original
    assert resp.request_id == "req_ws_preserve"
