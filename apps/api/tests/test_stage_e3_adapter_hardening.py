"""Offline contract-hardening regression tests for Stage E.3."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import aclosing

import httpx
import pytest

from app.services.llm.anthropic import AnthropicProvider
from app.services.llm.base import (
    LLMMessage,
    LLMProviderError,
    LLMStreamEvent,
    LLMTimeoutError,
)
from app.services.llm.groq import GroqProvider
from app.services.llm.http_transport import (
    ClassifiedProviderError,
    ProviderErrorCategory,
    iter_sse_events,
)
from app.services.llm.openai import OpenAIProvider


class _TrackedStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[str], *, fail_exc: Exception | None = None) -> None:
        self._chunks = chunks
        self._fail_exc = fail_exc
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk.encode("utf-8")
        if self._fail_exc is not None:
            raise self._fail_exc

    async def aclose(self) -> None:
        self.closed = True


def _msgs() -> list[LLMMessage]:
    return [LLMMessage(role="user", content="Hello")]


async def _collect(gen: AsyncIterator[LLMStreamEvent]) -> list[LLMStreamEvent]:
    async with aclosing(gen) as stream:
        return [ev async for ev in stream]


@pytest.mark.asyncio
async def test_sse_parser_crlf_no_space_blank_lines_and_event_reset() -> None:
    async def lines() -> AsyncIterator[str]:
        for line in [
            "event: orphaned\r",
            "\r",
            "\r",
            'data:{"a":1}\r',
            "\r",
            ":comment\r",
            "data: done\r",
            "\r",
        ]:
            yield line

    events = [item async for item in iter_sse_events(lines())]
    assert events == [(None, '{"a":1}'), (None, "done")]


@pytest.mark.asyncio
async def test_anthropic_stream_hardening_edge_cases() -> None:
    def make_transport(chunks: list[str]) -> httpx.MockTransport:
        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=_TrackedStream(chunks))
        return httpx.MockTransport(handler)

    # 1. Non-dict message_start.message.usage fails closed
    p1 = AnthropicProvider(
        api_key="ant-key",
        model_name="claude-sonnet-4",
        transport=make_transport([
            'event: message_start\ndata: {"type":"message_start","message":{"id":"m1","model":"claude-sonnet-4","usage":"bad"}}\n\n',
        ]),
    )
    with pytest.raises(ClassifiedProviderError) as exc1:
        await _collect(p1.stream_reply(_msgs()))
    assert exc1.value.category == ProviderErrorCategory.MALFORMED_RESPONSE

    # 2. message_delta with cache_creation only (nonzero breakdown while aggregate omitted/0) fails closed
    p2 = AnthropicProvider(
        api_key="ant-key",
        model_name="claude-sonnet-4",
        transport=make_transport([
            'event: message_start\ndata: {"type":"message_start","message":{"id":"m2","model":"claude-sonnet-4","usage":{"input_tokens":10}}}\n\n',
            'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2,"cache_creation":{"ephemeral_5m_input_tokens":99}}}\n\n',
            'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ]),
    )
    with pytest.raises(ClassifiedProviderError) as exc2:
        await _collect(p2.stream_reply(_msgs()))
    assert exc2.value.category == ProviderErrorCategory.MALFORMED_RESPONSE

    # 3. message_delta refusal fails closed
    p3 = AnthropicProvider(
        api_key="ant-key",
        model_name="claude-sonnet-4",
        transport=make_transport([
            'event: message_start\ndata: {"type":"message_start","message":{"id":"m3","model":"claude-sonnet-4","usage":{"input_tokens":10}}}\n\n',
            'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"refusal"}}\n\n',
        ]),
    )
    with pytest.raises(ClassifiedProviderError) as exc3:
        await _collect(p3.stream_reply(_msgs()))
    assert exc3.value.category == ProviderErrorCategory.INVALID_REQUEST
    assert exc3.value.is_definite_rejection is False

    # 4. content_block_start with initial text emits text_delta
    p4 = AnthropicProvider(
        api_key="ant-key",
        model_name="claude-sonnet-4",
        transport=make_transport([
            'event: message_start\ndata: {"type":"message_start","message":{"id":"m4","model":"claude-sonnet-4","usage":{"input_tokens":10}}}\n\n',
            'event: content_block_start\ndata: {"type":"content_block_start","content_block":{"type":"text","text":"Seed "}}\n\n',
            'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"text_delta","text":"text"}}\n\n',
            'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":3}}\n\n',
            'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ]),
    )
    evs = await _collect(p4.stream_reply(_msgs()))
    assert "".join(e.text for e in evs if e.type == "text_delta") == "Seed text"
    assert evs[-1].usage is not None and evs[-1].usage.total_tokens == 13


@pytest.mark.asyncio
async def test_groq_stream_invalid_finish_reason_and_empty_done() -> None:
    def make_transport(chunks: list[str]) -> httpx.MockTransport:
        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=_TrackedStream(chunks))
        return httpx.MockTransport(handler)

    bad_finish = GroqProvider(
        api_key="gsk-key",
        model_name="openai/gpt-oss-120b",
        transport=make_transport([
            'data: {"choices":[{"delta":{},"finish_reason":123}]}\n\n',
        ]),
    )
    with pytest.raises(LLMProviderError) as exc:
        await _collect(bad_finish.stream_reply(_msgs()))
    assert exc.value.is_definite_rejection is False

    empty_done = GroqProvider(
        api_key="gsk-key",
        model_name="openai/gpt-oss-120b",
        transport=make_transport(["data: [DONE]\n\n"]),
    )
    evs = await _collect(empty_done.stream_reply(_msgs()))
    assert len(evs) == 1
    assert evs[0].type == "done"
    assert evs[0].usage is None
    assert evs[0].finish_reason is None


@pytest.mark.asyncio
async def test_stream_midstream_network_errors_and_connect_timeout_sever_chains() -> None:
    # Mid-stream ReadError
    read_streams: list[_TrackedStream] = []

    def read_err_handler(_req: httpx.Request) -> httpx.Response:
        s = _TrackedStream(
            ['data: {"model":"gpt-4o-mini","choices":[{"delta":{"content":"Hi"}}]}\n\n'],
            fail_exc=httpx.ReadError("secret-bearer-leak"),
        )
        read_streams.append(s)
        return httpx.Response(200, stream=s)

    p_read = OpenAIProvider(api_key="sk-secret", model_name="gpt-4o-mini", transport=httpx.MockTransport(read_err_handler))
    with pytest.raises(ClassifiedProviderError) as exc_read:
        await _collect(p_read.stream_reply(_msgs()))
    assert exc_read.value.category == ProviderErrorCategory.TRANSPORT_ERROR
    assert exc_read.value.is_definite_rejection is False
    assert exc_read.value.__cause__ is None
    assert exc_read.value.__suppress_context__ is True
    assert "secret-bearer-leak" not in str(exc_read.value)
    assert read_streams[0].closed is True

    # Mid-stream ReadTimeout
    timeout_streams: list[_TrackedStream] = []

    def read_timeout_handler(_req: httpx.Request) -> httpx.Response:
        s = _TrackedStream(
            ['data: {"model":"gpt-4o-mini","choices":[{"delta":{"content":"Hi"}}]}\n\n'],
            fail_exc=httpx.ReadTimeout("timeout"),
        )
        timeout_streams.append(s)
        return httpx.Response(200, stream=s)

    p_to = OpenAIProvider(api_key="sk-secret", model_name="gpt-4o-mini", transport=httpx.MockTransport(read_timeout_handler))
    with pytest.raises(LLMTimeoutError) as exc_to:
        await _collect(p_to.stream_reply(_msgs()))
    assert exc_to.value.__cause__ is None
    assert exc_to.value.__suppress_context__ is True
    assert timeout_streams[0].closed is True

    # Pre-dispatch ConnectTimeout
    def connect_timeout_handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("connect failed")

    p_ct = OpenAIProvider(api_key="sk-secret", model_name="gpt-4o-mini", transport=httpx.MockTransport(connect_timeout_handler))
    with pytest.raises(ClassifiedProviderError) as exc_ct:
        await _collect(p_ct.stream_reply(_msgs()))
    assert exc_ct.value.category == ProviderErrorCategory.CONNECT_FAILURE
    assert exc_ct.value.is_definite_rejection is True
    assert exc_ct.value.__cause__ is None


@pytest.mark.asyncio
async def test_stream_early_break_cleanup_and_repeated_invocations() -> None:
    streams: list[_TrackedStream] = []

    def handler(_req: httpx.Request) -> httpx.Response:
        s = _TrackedStream([
            'data: {"model":"gpt-4o-mini","choices":[{"delta":{"content":"One"}}]}\n\n',
            'data: {"model":"gpt-4o-mini","choices":[{"delta":{"content":"Two"},"finish_reason":"stop"}]}\n\n',
            "data: [DONE]\n\n",
        ])
        streams.append(s)
        return httpx.Response(200, stream=s)

    provider = OpenAIProvider(api_key="sk-secret", model_name="gpt-4o-mini", transport=httpx.MockTransport(handler))

    # First call: early break closes stream immediately
    async with aclosing(provider.stream_reply(_msgs())) as stream:
        async for ev in stream:
            if ev.type == "text_delta":
                assert ev.text == "One"
                break
    assert streams[0].closed is True

    # Second call on same provider instance succeeds cleanly with fresh state
    evs = await _collect(provider.stream_reply(_msgs()))
    assert [e.text for e in evs if e.type == "text_delta"] == ["One", "Two"]
    assert evs[-1].type == "done" and evs[-1].finish_reason == "stop"
    assert streams[1].closed is True
