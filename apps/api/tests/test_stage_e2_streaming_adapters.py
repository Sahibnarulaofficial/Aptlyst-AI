"""Offline regression tests for Stage E.2 streaming provider adapters."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import aclosing

import httpx
import pytest

from app.services.llm.anthropic import AnthropicProvider
from app.services.llm.base import (
    BaseLLMProvider,
    LLMMessage,
    LLMProviderError,
    LLMResponse,
    LLMStreamEvent,
    LLMTimeoutError,
)
from app.services.llm.gemini import GeminiProvider
from app.services.llm.groq import GroqProvider
from app.services.llm.http_transport import (
    ClassifiedProviderError,
    ProviderErrorCategory,
    iter_sse_events,
)
from app.services.llm.mock import MockLLMProvider
from app.services.llm.openai import OpenAIProvider


class _TrackedSSEStream(httpx.AsyncByteStream):
    """Async byte stream that tracks close calls and optionally yields in chunks."""

    def __init__(self, chunks: list[str], *, delay: float = 0.0) -> None:
        self._chunks = chunks
        self._delay = delay
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            if self._delay > 0:
                await asyncio.sleep(self._delay)
            yield chunk.encode("utf-8")

    async def aclose(self) -> None:
        self.closed = True


def _sse_transport(
    chunks: list[str],
    *,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
    delay: float = 0.0,
    captured: list[httpx.Request] | None = None,
) -> tuple[httpx.MockTransport, list[_TrackedSSEStream]]:
    streams: list[_TrackedSSEStream] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured.append(request)
        stream = _TrackedSSEStream(chunks, delay=delay)
        streams.append(stream)
        return httpx.Response(
            status_code,
            headers=headers or {"content-type": "text/event-stream"},
            stream=stream,
        )

    return httpx.MockTransport(handler), streams


async def _collect(gen: AsyncIterator[LLMStreamEvent]) -> list[LLMStreamEvent]:
    return [ev async for ev in gen]


def _msgs() -> list[LLMMessage]:
    return [LLMMessage(role="user", content="Hello")]


@pytest.mark.asyncio
async def test_sse_parser_comments_multiline_and_trailing_event() -> None:
    async def lines() -> AsyncIterator[str]:
        for line in [
            ": keep-alive",
            "event: message_start",
            'data: {"a": 1}',
            "",
            'data: line1',
            'data: line2',
        ]:
            yield line

    events = [item async for item in iter_sse_events(lines())]
    assert events == [
        ("message_start", '{"a": 1}'),
        (None, "line1\nline2"),
    ]


@pytest.mark.asyncio
async def test_base_provider_default_stream_reply_not_implemented() -> None:
    class _Minimal(BaseLLMProvider):
        async def generate_reply(self, messages, system_prompt=None, temperature=0.7, max_tokens=1000, timeout_seconds=10.0):
            return LLMResponse(content="ok", model="m")

    with pytest.raises(NotImplementedError):
        await _collect(_Minimal().stream_reply(_msgs()))


@pytest.mark.asyncio
async def test_openai_stream_happy_path_usage_and_secret_hygiene() -> None:
    captured: list[httpx.Request] = []
    chunks = [
        'data: {"id":"chatcmpl-1","model":"gpt-4o-mini","choices":[{"delta":{"content":"Hel"}}]}\n\n',
        'data: {"id":"chatcmpl-1","model":"gpt-4o-mini","choices":[{"delta":{"content":"lo!"},"finish_reason":"stop"}]}\n\n',
        'data: {"id":"chatcmpl-1","model":"gpt-4o-mini","choices":[],"usage":{"prompt_tokens":20,"completion_tokens":5,"total_tokens":25,"prompt_tokens_details":{"cached_tokens":4}}}\n\n',
        "data: [DONE]\n\n",
    ]
    transport, streams = _sse_transport(chunks, headers={"x-request-id": "req-oa-1"}, captured=captured)
    provider = OpenAIProvider(api_key="sk-secret-openai", model_name="gpt-4o-mini", transport=transport)

    events = await _collect(provider.stream_reply(_msgs()))
    assert [e.text for e in events if e.type == "text_delta"] == ["Hel", "lo!"]
    done = events[-1]
    assert done.type == "done"
    assert done.model == "gpt-4o-mini"
    assert done.finish_reason == "stop"
    assert done.request_id == "req-oa-1"
    assert done.usage is not None
    assert done.usage.prompt_tokens == 20
    assert done.usage.completion_tokens == 5
    assert done.usage.total_tokens == 25
    assert done.usage.cached_prompt_tokens == 4
    assert streams[0].closed is True

    body = json.loads(captured[0].content.decode("utf-8"))
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}
    assert "sk-secret-openai" not in str(captured[0].url)


@pytest.mark.asyncio
async def test_openai_stream_no_usage_never_fabricated_and_interrupted_fails_closed() -> None:
    chunks = [
        'data: {"model":"gpt-4o-mini","choices":[{"delta":{"content":"Hi"},"finish_reason":"stop"}]}\n\n',
        "data: [DONE]\n\n",
    ]
    transport, _ = _sse_transport(chunks)
    events = await _collect(OpenAIProvider(api_key="k", model_name="gpt-4o-mini", transport=transport).stream_reply(_msgs()))
    assert events[-1].type == "done"
    assert events[-1].usage is None

    # Interrupted stream (missing [DONE])
    broken_transport, broken_streams = _sse_transport(
        ['data: {"model":"gpt-4o-mini","choices":[{"delta":{"content":"Hi"}}]}\n\n']
    )
    with pytest.raises(ClassifiedProviderError) as exc:
        await _collect(OpenAIProvider(api_key="k", model_name="gpt-4o-mini", transport=broken_transport).stream_reply(_msgs()))
    assert exc.value.category == ProviderErrorCategory.MALFORMED_RESPONSE
    assert exc.value.is_definite_rejection is False
    assert broken_streams[0].closed is True


@pytest.mark.asyncio
async def test_openai_stream_empty_body_and_midstream_error_and_malformed_json() -> None:
    empty_t, _ = _sse_transport([])
    with pytest.raises(ClassifiedProviderError):
        await _collect(OpenAIProvider(api_key="k", model_name="gpt-4o-mini", transport=empty_t).stream_reply(_msgs()))

    err_t, _ = _sse_transport(['data: {"error":{"message":"boom sk-leak"}}\n\n'])
    with pytest.raises(ClassifiedProviderError) as exc:
        await _collect(OpenAIProvider(api_key="sk-leak", model_name="gpt-4o-mini", transport=err_t).stream_reply(_msgs()))
    assert "sk-leak" not in str(exc.value)

    bad_json_t, _ = _sse_transport(["data: {not-json}\n\n"])
    with pytest.raises(ClassifiedProviderError):
        await _collect(OpenAIProvider(api_key="k", model_name="gpt-4o-mini", transport=bad_json_t).stream_reply(_msgs()))

    # Valid terminal empty completion (0 text deltas, clean [DONE])
    zero_delta_t, _ = _sse_transport([
        'data: {"model":"gpt-4o-mini","choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
        "data: [DONE]\n\n",
    ])
    evs = await _collect(OpenAIProvider(api_key="k", model_name="gpt-4o-mini", transport=zero_delta_t).stream_reply(_msgs()))
    assert len(evs) == 1 and evs[0].type == "done" and evs[0].finish_reason == "stop"


@pytest.mark.asyncio
async def test_gemini_stream_thinking_usage_secret_hygiene_and_errors() -> None:
    captured: list[httpx.Request] = []
    chunks = [
        'data: {"modelVersion":"gemini-helium","candidates":[{"content":{"parts":[{"text":"Part 1 "}]}}]}\n\n',
        'data: {"modelVersion":"gemini-helium","candidates":[{"finishReason":"STOP","content":{"parts":[{"text":"Part 2"}]}}],"usageMetadata":{"promptTokenCount":50,"candidatesTokenCount":12,"thoughtsTokenCount":8,"cachedContentTokenCount":10,"totalTokenCount":70}}\n\n',
    ]
    transport, streams = _sse_transport(chunks, headers={"x-goog-request-id": "req-g-1"}, captured=captured)
    provider = GeminiProvider(
        api_key="gem-secret-key",
        model_name="gemini-helium",
        thinking_level="low",
        transport=transport,
    )

    events = await _collect(provider.stream_reply(_msgs()))
    assert "".join(e.text for e in events if e.type == "text_delta") == "Part 1 Part 2"
    done = events[-1]
    assert done.type == "done"
    assert done.finish_reason == "STOP"
    assert done.model == "gemini-helium"
    assert done.request_id == "req-g-1"
    assert done.usage is not None
    assert done.usage.thinking_tokens == 8
    assert done.usage.cached_prompt_tokens == 10
    assert done.usage.total_tokens == 70
    assert streams[0].closed is True

    req = captured[0]
    assert "streamGenerateContent?alt=sse" in str(req.url)
    assert "gem-secret-key" not in str(req.url)
    assert req.headers["x-goog-api-key"] == "gem-secret-key"
    assert json.loads(req.content.decode("utf-8"))["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}

    # Interrupted stream (missing finishReason)
    interrupted_t, _ = _sse_transport([
        'data: {"modelVersion":"gemini-helium","candidates":[{"content":{"parts":[{"text":"Cut"}]}}]}\n\n'
    ])
    with pytest.raises(ClassifiedProviderError):
        await _collect(GeminiProvider(api_key="k", model_name="gemini-helium", transport=interrupted_t).stream_reply(_msgs()))

    # Safety block mid-stream
    safety_t, _ = _sse_transport([
        'data: {"candidates":[{"finishReason":"SAFETY"}]}\n\n'
    ])
    with pytest.raises(ClassifiedProviderError):
        await _collect(GeminiProvider(api_key="k", model_name="gemini-helium", transport=safety_t).stream_reply(_msgs()))


@pytest.mark.asyncio
async def test_anthropic_stream_cache_ttl_and_unsupported_block_rejection() -> None:
    captured: list[httpx.Request] = []
    chunks = [
        'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","model":"claude-sonnet-4","usage":{"input_tokens":100,"cache_read_input_tokens":20,"cache_creation_input_tokens":30,"cache_creation":{"ephemeral_5m_input_tokens":10,"ephemeral_1h_input_tokens":20}}}}\n\n',
        'event: content_block_start\ndata: {"type":"content_block_start","content_block":{"type":"text","text":""}}\n\n',
        'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"text_delta","text":"Hi "}}\n\n',
        'event: ping\ndata: {"type":"ping"}\n\n',
        'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"text_delta","text":"Claude"}}\n\n',
        'event: content_block_stop\ndata: {"type":"content_block_stop"}\n\n',
        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":7}}\n\n',
        'event: message_stop\ndata: {"type":"message_stop"}\n\n',
    ]
    transport, streams = _sse_transport(chunks, headers={"request-id": "req-anth-1"}, captured=captured)
    provider = AnthropicProvider(api_key="ant-secret-key", model_name="claude-sonnet-4", transport=transport)

    events = await _collect(provider.stream_reply(_msgs()))
    assert "".join(e.text for e in events if e.type == "text_delta") == "Hi Claude"
    done = events[-1]
    assert done.type == "done"
    assert done.model == "claude-sonnet-4"
    assert done.finish_reason == "end_turn"
    assert done.request_id == "req-anth-1"
    assert done.usage is not None
    assert done.usage.prompt_tokens == 150
    assert done.usage.cached_prompt_tokens == 20
    assert done.usage.cache_creation_5m_prompt_tokens == 10
    assert done.usage.cache_creation_1h_prompt_tokens == 20
    assert done.usage.completion_tokens == 7
    assert done.usage.total_tokens == 157
    assert streams[0].closed is True
    assert "ant-secret-key" not in str(captured[0].url)
    assert captured[0].headers["x-api-key"] == "ant-secret-key"

    # Unsupported block type fails closed
    bad_block_t, _ = _sse_transport([
        'event: message_start\ndata: {"type":"message_start","message":{"id":"m","model":"claude-sonnet-4","usage":{"input_tokens":5}}}\n\n',
        'event: content_block_start\ndata: {"type":"content_block_start","content_block":{"type":"tool_use"}}\n\n',
    ])
    with pytest.raises(ClassifiedProviderError):
        await _collect(AnthropicProvider(api_key="k", model_name="claude-sonnet-4", transport=bad_block_t).stream_reply(_msgs()))

    # Missing message_stop fails closed
    eof_t, _ = _sse_transport([
        'event: message_start\ndata: {"type":"message_start","message":{"id":"m","model":"claude-sonnet-4","usage":{"input_tokens":5}}}\n\n',
        'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"text_delta","text":"partial"}}\n\n',
    ])
    with pytest.raises(ClassifiedProviderError):
        await _collect(AnthropicProvider(api_key="k", model_name="claude-sonnet-4", transport=eof_t).stream_reply(_msgs()))

    # Stream error event fails closed
    err_t, _ = _sse_transport([
        'event: error\ndata: {"type":"error","error":{"type":"overloaded_error","message":"ant-secret"}}\n\n'
    ])
    with pytest.raises(ClassifiedProviderError) as exc:
        await _collect(AnthropicProvider(api_key="ant-secret", model_name="claude-sonnet-4", transport=err_t).stream_reply(_msgs()))
    assert "ant-secret" not in str(exc.value)


@pytest.mark.asyncio
async def test_groq_stream_happy_path_never_leaks_reasoning_and_interrupted() -> None:
    chunks = [
        'data: {"id":"chatcmpl-g1","model":"openai/gpt-oss-120b","choices":[{"delta":{"reasoning":"internal chain"}}]}\n\n',
        'data: {"id":"chatcmpl-g1","model":"openai/gpt-oss-120b","choices":[{"delta":{"content":"Answer"}}]}\n\n',
        'data: {"id":"chatcmpl-g1","model":"openai/gpt-oss-120b","choices":[{"delta":{},"finish_reason":"stop"}],"x_groq":{"usage":{"prompt_tokens":15,"completion_tokens":3,"total_tokens":18}}}\n\n',
        "data: [DONE]\n\n",
    ]
    transport, streams = _sse_transport(chunks)
    provider = GroqProvider(api_key="gsk-secret", model_name="openai/gpt-oss-120b", transport=transport)

    events = await _collect(provider.stream_reply(_msgs()))
    assert [e.text for e in events if e.type == "text_delta"] == ["Answer"]
    done = events[-1]
    assert done.type == "done"
    assert done.usage is not None and done.usage.total_tokens == 18
    assert streams[0].closed is True

    # Interrupted Groq stream
    eof_t, eof_s = _sse_transport([
        'data: {"choices":[{"delta":{"content":"cut"}}]}\n\n'
    ])
    with pytest.raises(LLMProviderError) as exc:
        await _collect(GroqProvider(api_key="k", model_name="m", transport=eof_t).stream_reply(_msgs()))
    assert exc.value.is_definite_rejection is False
    assert eof_s[0].closed is True


@pytest.mark.asyncio
async def test_stream_http_error_cancellation_and_cleanup() -> None:
    # Pre-stream HTTP 401
    err_t, err_s = _sse_transport([], status_code=401)
    with pytest.raises(ClassifiedProviderError) as exc:
        await _collect(OpenAIProvider(api_key="sk-secret", model_name="gpt-4o-mini", transport=err_t).stream_reply(_msgs()))
    assert exc.value.status_code == 401
    assert exc.value.is_definite_rejection is True
    assert "sk-secret" not in str(exc.value)
    assert err_s[0].closed is True

    # Mid-stream cancellation closes underlying HTTP stream
    slow_chunks = [
        'data: {"model":"gpt-4o-mini","choices":[{"delta":{"content":"A"}}]}\n\n',
        'data: {"model":"gpt-4o-mini","choices":[{"delta":{"content":"B"}}]}\n\n',
        "data: [DONE]\n\n",
    ]
    cancel_t, cancel_s = _sse_transport(slow_chunks, delay=0.05)
    provider = OpenAIProvider(api_key="k", model_name="gpt-4o-mini", transport=cancel_t)

    async def consume_then_cancel() -> None:
        async with aclosing(provider.stream_reply(_msgs())) as stream:
            async for ev in stream:
                if ev.type == "text_delta":
                    raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await consume_then_cancel()
    assert cancel_s[0].closed is True


@pytest.mark.asyncio
async def test_mock_provider_stream_determinism_errors_and_timeout() -> None:
    p = MockLLMProvider(canned_response="Hello streaming world!", stream_chunk_size=6)
    events = await _collect(p.stream_reply(_msgs()))
    reconstructed = "".join(e.text for e in events if e.type == "text_delta")
    assert reconstructed == "Hello streaming world!"
    assert events[-1].type == "done"
    assert events[-1].usage is not None
    assert p.call_count == 1

    # Mid-stream simulated failure
    fail_mid = MockLLMProvider(canned_response="Hello streaming world!", stream_chunk_size=5, force_stream_error_after_chunks=2)
    received: list[str] = []
    with pytest.raises(LLMProviderError) as exc:
        async for ev in fail_mid.stream_reply(_msgs()):
            if ev.type == "text_delta":
                received.append(ev.text)
    assert len(received) == 2
    assert exc.value.is_definite_rejection is False

    # Pre-stream simulated timeout
    with pytest.raises(LLMTimeoutError):
        await _collect(MockLLMProvider(force_timeout=True).stream_reply(_msgs()))
