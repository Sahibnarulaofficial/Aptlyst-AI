"""Anthropic Claude BYOK LLM provider adapter and non-billable API-key validator.

Uses direct asynchronous HTTP (`httpx`) via the shared `http_transport` foundation:
- Messages API:   `POST https://api.anthropic.com/v1/messages`
- Key Validation: `GET  https://api.anthropic.com/v1/models` (non-billable metadata check)

Security invariants:
- Fixed official HTTPS host (`https://api.anthropic.com`) only (no user-supplied base URLs).
- API key is transmitted EXCLUSIVELY in the `x-api-key` HTTP header — NEVER in
  URL query parameters, URL paths, request bodies, logs, exceptions, or diagnostics.
- Model IDs are validated against a strict allowlist pattern.
- Zero automatic retries and `follow_redirects=False` on validator requests.
- `asyncio.CancelledError` is always propagated untouched.
- Exception chains are severed (`from None`) so secret-bearing httpx Request objects
  and headers cannot leak through tracebacks, structured logs, or API errors.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Any

import httpx
from pydantic import SecretStr

from app.services.llm.base import (
    BaseLLMProvider,
    LLMConfigurationError,
    LLMMessage,
    LLMResponse,
    LLMStreamEvent,
    LLMUsage,
)
from app.services.llm.byok_validator import (
    BYOKKeyValidator,
    BYOKValidationResult,
    BYOKValidationStatus,
    BYOKValidatorRegistry,
)
from app.services.llm.http_transport import (
    ClassifiedProviderError,
    ProviderErrorCategory,
    ProviderHttpTimeout,
    post_json_with_sanitized_errors,
    stream_sse_post,
)

logger = logging.getLogger(__name__)

ANTHROPIC_API_BASE_URL = "https://api.anthropic.com"
ANTHROPIC_MESSAGES_URL = f"{ANTHROPIC_API_BASE_URL}/v1/messages"
ANTHROPIC_MODELS_URL = f"{ANTHROPIC_API_BASE_URL}/v1/models"
ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_REQUEST_ID_HEADERS: tuple[str, ...] = ("request-id", "x-request-id")

_SAFE_MODEL_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
_ALLOWED_MESSAGE_ROLES: frozenset[str] = frozenset({"system", "user", "assistant"})


def _malformed_response_error(
    message: str,
    *,
    request_id: str | None = None,
    latency_ms: int = 0,
) -> ClassifiedProviderError:
    return ClassifiedProviderError(
        message,
        category=ProviderErrorCategory.MALFORMED_RESPONSE,
        status_code=200,
        is_definite_rejection=False,
        request_id=request_id,
        latency_ms=latency_ms,
    )


def _require_non_negative_int(
    value: Any,
    field_name: str,
    *,
    request_id: str | None = None,
    latency_ms: int = 0,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _malformed_response_error(
            f"Anthropic {field_name} is not an integer ({type(value).__name__}); outcome is ambiguous.",
            request_id=request_id,
            latency_ms=latency_ms,
        )
    if value < 0:
        raise _malformed_response_error(
            f"Anthropic {field_name} is negative ({value}); outcome is ambiguous.",
            request_id=request_id,
            latency_ms=latency_ms,
        )
    return value


class AnthropicProvider(BaseLLMProvider):
    """Anthropic Messages API BYOK provider adapter (registered as `claude`)."""

    provider_name: str = "claude"

    def __init__(
        self,
        api_key: str,
        model_name: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        clean_key = (api_key or "").strip()
        if not clean_key:
            raise LLMConfigurationError("Anthropic API key must be non-empty.")
        clean_model = (model_name or "").strip()
        if not clean_model or not _SAFE_MODEL_PATTERN.match(clean_model):
            raise LLMConfigurationError("Anthropic model_name is missing or contains unsafe characters.")

        self.model_name = clean_model
        self._api_key = clean_key
        self._transport = transport

    def __repr__(self) -> str:
        return f"AnthropicProvider(model_name={self.model_name!r})"

    async def generate_reply(
        self,
        messages: list[LLMMessage],
        system_prompt: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 1000,
        timeout_seconds: float = 10.0,
    ) -> LLMResponse:
        request_body = self._build_request_body(messages, system_prompt, temperature, max_tokens)
        # API key exclusively in `x-api-key` header — never in URL, query params, or body.
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        timeout = ProviderHttpTimeout(
            connect=5.0,
            read=timeout_seconds,
            write=10.0,
            pool=5.0,
        )

        payload, meta = await post_json_with_sanitized_errors(
            provider_name=self.provider_name,
            url=ANTHROPIC_MESSAGES_URL,
            headers=headers,
            json_body=request_body,
            timeout=timeout,
            request_id_headers=ANTHROPIC_REQUEST_ID_HEADERS,
            rate_limit_is_definite=False,
            transport=self._transport,
        )
        return self._parse_response(payload, meta.latency_ms, header_request_id=meta.request_id)

    async def stream_reply(
        self,
        messages: list[LLMMessage],
        system_prompt: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 1000,
        timeout_seconds: float = 10.0,
    ) -> AsyncIterator[LLMStreamEvent]:
        request_body = self._build_request_body(messages, system_prompt, temperature, max_tokens)
        request_body["stream"] = True
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        timeout = ProviderHttpTimeout(
            connect=5.0,
            read=timeout_seconds,
            write=10.0,
            pool=5.0,
        )

        last_latency_ms = 0
        request_id: str | None = None
        returned_model: str | None = None
        stop_reason: str | None = None
        input_tokens: int | None = None
        output_tokens: int | None = None
        cache_read_tokens = 0
        c5m_tokens = 0
        c1h_tokens = 0
        saw_message_stop = False

        async with aclosing(
            stream_sse_post(
                provider_name=self.provider_name,
                url=ANTHROPIC_MESSAGES_URL,
                headers=headers,
                json_body=request_body,
                timeout=timeout,
                request_id_headers=ANTHROPIC_REQUEST_ID_HEADERS,
                rate_limit_is_definite=False,
                transport=self._transport,
            )
        ) as sse_stream:
            async for event_name, data, meta in sse_stream:
                last_latency_ms = meta.latency_ms
                request_id = request_id or meta.request_id

                try:
                    payload = json.loads(data)
                except Exception:
                    raise _malformed_response_error(
                        "Anthropic stream emitted invalid JSON event; outcome is ambiguous.",
                        request_id=request_id,
                        latency_ms=last_latency_ms,
                    ) from None

                if not isinstance(payload, dict):
                    raise _malformed_response_error(
                        "Anthropic stream emitted non-object JSON event; outcome is ambiguous.",
                        request_id=request_id,
                        latency_ms=last_latency_ms,
                    )

                resolved_type = event_name or payload.get("type")
                if resolved_type == "ping":
                    continue

                if resolved_type == "error":
                    raise ClassifiedProviderError(
                        "Anthropic returned an error event during streaming; outcome is ambiguous.",
                        category=ProviderErrorCategory.SERVER_ERROR,
                        status_code=200,
                        is_definite_rejection=False,
                        request_id=request_id,
                        latency_ms=last_latency_ms,
                    )

                if resolved_type == "message_start":
                    msg = payload.get("message")
                    if not isinstance(msg, dict):
                        raise _malformed_response_error(
                            "Anthropic stream message_start missing 'message' object; outcome is ambiguous.",
                            request_id=request_id,
                            latency_ms=last_latency_ms,
                        )
                    raw_id = msg.get("id")
                    if request_id is None and isinstance(raw_id, str) and raw_id.strip():
                        request_id = raw_id.strip()
                    raw_model = msg.get("model")
                    if isinstance(raw_model, str) and raw_model.strip():
                        returned_model = raw_model.strip()
                    raw_usage = msg.get("usage")
                    if raw_usage is not None:
                        if not isinstance(raw_usage, dict):
                            raise _malformed_response_error(
                                "Anthropic stream message_start.message.usage is not an object; outcome is ambiguous.",
                                request_id=request_id,
                                latency_ms=last_latency_ms,
                            )
                        input_tokens, out_opt, cache_read_tokens, c5m_tokens, c1h_tokens = (
                            self._parse_stream_usage_fields(
                                raw_usage,
                                require_input=True,
                                require_output=False,
                                request_id=request_id,
                                latency_ms=last_latency_ms,
                            )
                        )
                        if out_opt is not None:
                            output_tokens = out_opt
                    continue

                if resolved_type == "content_block_start":
                    block = payload.get("content_block")
                    if not isinstance(block, dict) or block.get("type") != "text":
                        raise _malformed_response_error(
                            "Anthropic stream contains an unsupported content block type; outcome is ambiguous.",
                            request_id=request_id,
                            latency_ms=last_latency_ms,
                        )
                    initial_text = block.get("text")
                    if initial_text is not None:
                        if not isinstance(initial_text, str):
                            raise _malformed_response_error(
                                "Anthropic stream content_block.text is not a string; outcome is ambiguous.",
                                request_id=request_id,
                                latency_ms=last_latency_ms,
                            )
                        if initial_text:
                            yield LLMStreamEvent(
                                type="text_delta",
                                text=initial_text,
                                model=returned_model,
                                request_id=request_id,
                            )
                    continue

                if resolved_type == "content_block_delta":
                    delta = payload.get("delta")
                    if not isinstance(delta, dict) or delta.get("type") != "text_delta":
                        raise _malformed_response_error(
                            "Anthropic stream contains an unsupported delta type; outcome is ambiguous.",
                            request_id=request_id,
                            latency_ms=last_latency_ms,
                        )
                    text_piece = delta.get("text")
                    if not isinstance(text_piece, str):
                        raise _malformed_response_error(
                            "Anthropic stream text_delta missing valid string 'text'; outcome is ambiguous.",
                            request_id=request_id,
                            latency_ms=last_latency_ms,
                        )
                    if text_piece:
                        yield LLMStreamEvent(
                            type="text_delta",
                            text=text_piece,
                            model=returned_model,
                            request_id=request_id,
                        )
                    continue

                if resolved_type == "content_block_stop":
                    continue

                if resolved_type == "message_delta":
                    delta = payload.get("delta")
                    if isinstance(delta, dict):
                        raw_stop = delta.get("stop_reason")
                        if raw_stop is not None:
                            if not isinstance(raw_stop, str) or not raw_stop.strip():
                                raise _malformed_response_error(
                                    "Anthropic stream stop_reason is invalid; outcome is ambiguous.",
                                    request_id=request_id,
                                    latency_ms=last_latency_ms,
                                )
                            stop_reason = raw_stop.strip()
                            if stop_reason.lower() == "refusal":
                                raise ClassifiedProviderError(
                                    "Anthropic refused to complete the request; outcome is ambiguous.",
                                    category=ProviderErrorCategory.INVALID_REQUEST,
                                    status_code=200,
                                    is_definite_rejection=False,
                                    request_id=request_id,
                                    latency_ms=last_latency_ms,
                                )
                    raw_usage = payload.get("usage")
                    if raw_usage is not None:
                        if not isinstance(raw_usage, dict):
                            raise _malformed_response_error(
                                "Anthropic stream message_delta.usage is not an object; outcome is ambiguous.",
                                request_id=request_id,
                                latency_ms=last_latency_ms,
                            )
                        if "output_tokens" in raw_usage:
                            output_tokens = _require_non_negative_int(
                                raw_usage.get("output_tokens"),
                                "usage.output_tokens",
                                request_id=request_id,
                                latency_ms=last_latency_ms,
                            )
                        if (
                            "input_tokens" in raw_usage
                            or "cache_read_input_tokens" in raw_usage
                            or "cache_creation_input_tokens" in raw_usage
                            or "cache_creation" in raw_usage
                        ):
                            in_opt, out_opt, cr, c5, c1 = self._parse_stream_usage_fields(
                                raw_usage,
                                require_input=False,
                                require_output=False,
                                request_id=request_id,
                                latency_ms=last_latency_ms,
                            )
                            if in_opt is not None:
                                input_tokens = in_opt
                            if out_opt is not None:
                                output_tokens = out_opt
                            if "cache_read_input_tokens" in raw_usage:
                                cache_read_tokens = cr
                            if "cache_creation_input_tokens" in raw_usage or "cache_creation" in raw_usage:
                                c5m_tokens = c5
                                c1h_tokens = c1
                    continue

                if resolved_type == "message_stop":
                    saw_message_stop = True
                    break

        if not saw_message_stop:
            raise _malformed_response_error(
                "Anthropic stream ended before 'message_stop'; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=last_latency_ms,
            )

        usage: LLMUsage | None = None
        if input_tokens is not None and output_tokens is not None:
            prompt_tokens = input_tokens + cache_read_tokens + c5m_tokens + c1h_tokens
            usage = LLMUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=output_tokens,
                total_tokens=prompt_tokens + output_tokens,
                cached_prompt_tokens=cache_read_tokens,
                cache_creation_5m_prompt_tokens=c5m_tokens,
                cache_creation_1h_prompt_tokens=c1h_tokens,
            )

        yield LLMStreamEvent(
            type="done",
            model=returned_model,
            usage=usage,
            finish_reason=stop_reason,
            latency_ms=last_latency_ms,
            request_id=request_id,
        )

    def _parse_stream_usage_fields(
        self,
        raw_usage: dict[str, Any],
        *,
        require_input: bool,
        require_output: bool,
        request_id: str | None = None,
        latency_ms: int = 0,
    ) -> tuple[int | None, int | None, int, int, int]:
        input_tokens: int | None = None
        if "input_tokens" in raw_usage:
            input_tokens = _require_non_negative_int(
                raw_usage.get("input_tokens"),
                "usage.input_tokens",
                request_id=request_id,
                latency_ms=latency_ms,
            )
        elif require_input:
            raise _malformed_response_error(
                "Anthropic usage missing 'input_tokens'; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=latency_ms,
            )

        output_tokens: int | None = None
        if "output_tokens" in raw_usage:
            output_tokens = _require_non_negative_int(
                raw_usage.get("output_tokens"),
                "usage.output_tokens",
                request_id=request_id,
                latency_ms=latency_ms,
            )
        elif require_output:
            raise _malformed_response_error(
                "Anthropic usage missing 'output_tokens'; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=latency_ms,
            )

        raw_cache_read = raw_usage.get("cache_read_input_tokens")
        cache_read_tokens = (
            0
            if raw_cache_read is None
            else _require_non_negative_int(
                raw_cache_read,
                "usage.cache_read_input_tokens",
                request_id=request_id,
                latency_ms=latency_ms,
            )
        )

        raw_cache_creation_agg = raw_usage.get("cache_creation_input_tokens")
        cache_creation_total = (
            0
            if raw_cache_creation_agg is None
            else _require_non_negative_int(
                raw_cache_creation_agg,
                "usage.cache_creation_input_tokens",
                request_id=request_id,
                latency_ms=latency_ms,
            )
        )

        cache_creation_obj = raw_usage.get("cache_creation")
        if cache_creation_total > 0:
            if not isinstance(cache_creation_obj, dict):
                raise _malformed_response_error(
                    "Anthropic usage.cache_creation breakdown is required when cache_creation_input_tokens > 0; outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            if "ephemeral_5m_input_tokens" not in cache_creation_obj:
                raise _malformed_response_error(
                    "Anthropic usage.cache_creation missing 'ephemeral_5m_input_tokens'; outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            if "ephemeral_1h_input_tokens" not in cache_creation_obj:
                raise _malformed_response_error(
                    "Anthropic usage.cache_creation missing 'ephemeral_1h_input_tokens'; outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            c5m_tokens = _require_non_negative_int(
                cache_creation_obj.get("ephemeral_5m_input_tokens"),
                "usage.cache_creation.ephemeral_5m_input_tokens",
                request_id=request_id,
                latency_ms=latency_ms,
            )
            c1h_tokens = _require_non_negative_int(
                cache_creation_obj.get("ephemeral_1h_input_tokens"),
                "usage.cache_creation.ephemeral_1h_input_tokens",
                request_id=request_id,
                latency_ms=latency_ms,
            )
            if c5m_tokens + c1h_tokens != cache_creation_total:
                raise _malformed_response_error(
                    "Anthropic cache_creation TTL breakdown sum does not equal cache_creation_input_tokens; outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
        else:
            if cache_creation_obj is None:
                c5m_tokens = 0
                c1h_tokens = 0
            elif not isinstance(cache_creation_obj, dict):
                raise _malformed_response_error(
                    "Anthropic usage.cache_creation is not an object; outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            else:
                raw_5m = cache_creation_obj.get("ephemeral_5m_input_tokens")
                raw_1h = cache_creation_obj.get("ephemeral_1h_input_tokens")
                c5m_tokens = (
                    0
                    if raw_5m is None
                    else _require_non_negative_int(
                        raw_5m,
                        "usage.cache_creation.ephemeral_5m_input_tokens",
                        request_id=request_id,
                        latency_ms=latency_ms,
                    )
                )
                c1h_tokens = (
                    0
                    if raw_1h is None
                    else _require_non_negative_int(
                        raw_1h,
                        "usage.cache_creation.ephemeral_1h_input_tokens",
                        request_id=request_id,
                        latency_ms=latency_ms,
                    )
                )
                if c5m_tokens + c1h_tokens != 0:
                    raise _malformed_response_error(
                        "Anthropic cache_creation TTL breakdown is non-zero while cache_creation_input_tokens is 0; outcome is ambiguous.",
                        request_id=request_id,
                        latency_ms=latency_ms,
                    )

        return input_tokens, output_tokens, cache_read_tokens, c5m_tokens, c1h_tokens

    def _build_request_body(
        self,
        messages: list[LLMMessage],
        system_prompt: str | None,
        temperature: float,
        max_tokens: int,
    ) -> dict[str, Any]:
        system_parts: list[str] = []
        if system_prompt:
            if not isinstance(system_prompt, str):
                raise LLMConfigurationError("Anthropic system_prompt must be a string.")
            system_parts.append(system_prompt)

        api_messages: list[dict[str, str]] = []
        for msg in messages:
            role = getattr(msg, "role", None)
            content = getattr(msg, "content", None)
            if role not in _ALLOWED_MESSAGE_ROLES:
                raise LLMConfigurationError(f"Unsupported message role for Anthropic: {role!r}.")
            if not isinstance(content, str) or not content:
                raise LLMConfigurationError("Message content for Anthropic must be a non-empty string.")
            if role == "system":
                system_parts.append(content)
                continue
            api_messages.append({"role": role, "content": content})

        if not api_messages:
            raise LLMConfigurationError(
                "Anthropic request requires at least one non-system user or assistant message."
            )

        body: dict[str, Any] = {
            "model": self.model_name,
            "messages": api_messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if system_parts:
            body["system"] = "\n\n".join(system_parts)
        return body

    def _parse_response(
        self,
        response_json: dict[str, Any],
        latency_ms: int,
        *,
        header_request_id: str | None = None,
    ) -> LLMResponse:
        # 1. Response ID (required)
        raw_id = response_json.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise _malformed_response_error(
                "Anthropic response missing valid 'id'; outcome is ambiguous.",
                request_id=header_request_id,
                latency_ms=latency_ms,
            )
        body_request_id = raw_id.strip()
        request_id = header_request_id or body_request_id

        # 2. Optional structural envelope fields (fail closed if contradictory)
        raw_type = response_json.get("type")
        if raw_type is not None and raw_type != "message":
            raise _malformed_response_error(
                "Anthropic response has unexpected 'type'; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=latency_ms,
            )

        raw_role = response_json.get("role")
        if raw_role is not None and raw_role != "assistant":
            raise _malformed_response_error(
                "Anthropic response has unexpected 'role'; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=latency_ms,
            )

        # 3. Model identifier (required; never fabricate)
        raw_model = response_json.get("model")
        if not isinstance(raw_model, str) or not raw_model.strip():
            raise _malformed_response_error(
                "Anthropic response missing valid 'model'; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=latency_ms,
            )
        returned_model = raw_model.strip()

        # 4. Stop reason (required; handle refusal explicitly)
        raw_stop_reason = response_json.get("stop_reason")
        if not isinstance(raw_stop_reason, str) or not raw_stop_reason.strip():
            raise _malformed_response_error(
                "Anthropic response missing valid 'stop_reason'; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=latency_ms,
            )
        stop_reason = raw_stop_reason.strip()

        if stop_reason.lower() == "refusal":
            raise ClassifiedProviderError(
                "Anthropic refused to complete the request; outcome is ambiguous.",
                category=ProviderErrorCategory.INVALID_REQUEST,
                status_code=200,
                is_definite_rejection=False,
                request_id=request_id,
                latency_ms=latency_ms,
            )

        # 5. Content blocks (fail closed: every block must be a valid 'text' block;
        # never silently discard unsupported or mixed content blocks)
        content_blocks = response_json.get("content")
        if not isinstance(content_blocks, list) or len(content_blocks) == 0:
            raise _malformed_response_error(
                "Anthropic response 'content' is missing or empty; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=latency_ms,
            )

        text_chunks: list[str] = []
        for block in content_blocks:
            if not isinstance(block, dict):
                raise _malformed_response_error(
                    "Anthropic response contains a non-object content block; outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            block_type = block.get("type")
            if not isinstance(block_type, str) or block_type != "text":
                raise _malformed_response_error(
                    "Anthropic response contains an unsupported content block type; outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            block_text = block.get("text")
            if not isinstance(block_text, str):
                raise _malformed_response_error(
                    "Anthropic text content block is missing valid string 'text'; outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            if not block_text.strip():
                raise _malformed_response_error(
                    "Anthropic text content block is empty or whitespace-only; outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            text_chunks.append(block_text)

        if not text_chunks:
            raise _malformed_response_error(
                "Anthropic response contains no supported text blocks; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=latency_ms,
            )
        content_text = "".join(text_chunks)

        # 6. Usage validation and cache-creation TTL breakdown invariant
        raw_usage = response_json.get("usage")
        if not isinstance(raw_usage, dict):
            raise _malformed_response_error(
                "Anthropic response missing 'usage'; cannot safely account for token costs; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=latency_ms,
            )

        if "input_tokens" not in raw_usage:
            raise _malformed_response_error(
                "Anthropic usage missing 'input_tokens'; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=latency_ms,
            )
        if "output_tokens" not in raw_usage:
            raise _malformed_response_error(
                "Anthropic usage missing 'output_tokens'; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=latency_ms,
            )

        input_tokens = _require_non_negative_int(
            raw_usage.get("input_tokens"),
            "usage.input_tokens",
            request_id=request_id,
            latency_ms=latency_ms,
        )
        output_tokens = _require_non_negative_int(
            raw_usage.get("output_tokens"),
            "usage.output_tokens",
            request_id=request_id,
            latency_ms=latency_ms,
        )

        raw_cache_read = raw_usage.get("cache_read_input_tokens")
        if raw_cache_read is None:
            cache_read_tokens = 0
        else:
            cache_read_tokens = _require_non_negative_int(
                raw_cache_read,
                "usage.cache_read_input_tokens",
                request_id=request_id,
                latency_ms=latency_ms,
            )

        raw_cache_creation_agg = raw_usage.get("cache_creation_input_tokens")
        if raw_cache_creation_agg is None:
            cache_creation_total = 0
        else:
            cache_creation_total = _require_non_negative_int(
                raw_cache_creation_agg,
                "usage.cache_creation_input_tokens",
                request_id=request_id,
                latency_ms=latency_ms,
            )

        cache_creation_obj = raw_usage.get("cache_creation")
        if cache_creation_total > 0:
            # Critical invariant: positive aggregate cache creation REQUIRES valid TTL breakdown
            # whose sum exactly equals cache_creation_input_tokens. Never guess or fold TTLs.
            if not isinstance(cache_creation_obj, dict):
                raise _malformed_response_error(
                    "Anthropic usage.cache_creation breakdown is required when cache_creation_input_tokens > 0; outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            if "ephemeral_5m_input_tokens" not in cache_creation_obj:
                raise _malformed_response_error(
                    "Anthropic usage.cache_creation missing 'ephemeral_5m_input_tokens'; outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            if "ephemeral_1h_input_tokens" not in cache_creation_obj:
                raise _malformed_response_error(
                    "Anthropic usage.cache_creation missing 'ephemeral_1h_input_tokens'; outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            c5m_tokens = _require_non_negative_int(
                cache_creation_obj.get("ephemeral_5m_input_tokens"),
                "usage.cache_creation.ephemeral_5m_input_tokens",
                request_id=request_id,
                latency_ms=latency_ms,
            )
            c1h_tokens = _require_non_negative_int(
                cache_creation_obj.get("ephemeral_1h_input_tokens"),
                "usage.cache_creation.ephemeral_1h_input_tokens",
                request_id=request_id,
                latency_ms=latency_ms,
            )
            if c5m_tokens + c1h_tokens != cache_creation_total:
                raise _malformed_response_error(
                    "Anthropic cache_creation TTL breakdown sum does not equal cache_creation_input_tokens; outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
        else:
            # Aggregate cache creation is 0: absent breakdown is allowed; if present, validate consistency.
            if cache_creation_obj is None:
                c5m_tokens = 0
                c1h_tokens = 0
            elif not isinstance(cache_creation_obj, dict):
                raise _malformed_response_error(
                    "Anthropic usage.cache_creation is not an object; outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            else:
                raw_5m = cache_creation_obj.get("ephemeral_5m_input_tokens")
                raw_1h = cache_creation_obj.get("ephemeral_1h_input_tokens")
                c5m_tokens = (
                    0
                    if raw_5m is None
                    else _require_non_negative_int(
                        raw_5m,
                        "usage.cache_creation.ephemeral_5m_input_tokens",
                        request_id=request_id,
                        latency_ms=latency_ms,
                    )
                )
                c1h_tokens = (
                    0
                    if raw_1h is None
                    else _require_non_negative_int(
                        raw_1h,
                        "usage.cache_creation.ephemeral_1h_input_tokens",
                        request_id=request_id,
                        latency_ms=latency_ms,
                    )
                )
                if c5m_tokens + c1h_tokens != 0:
                    raise _malformed_response_error(
                        "Anthropic cache_creation TTL breakdown is non-zero while cache_creation_input_tokens is 0; outcome is ambiguous.",
                        request_id=request_id,
                        latency_ms=latency_ms,
                    )

        prompt_tokens = input_tokens + cache_read_tokens + c5m_tokens + c1h_tokens
        total_tokens = prompt_tokens + output_tokens

        return LLMResponse(
            content=content_text,
            model=returned_model,
            usage=LLMUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=output_tokens,
                total_tokens=total_tokens,
                cached_prompt_tokens=cache_read_tokens,
                cache_creation_5m_prompt_tokens=c5m_tokens,
                cache_creation_1h_prompt_tokens=c1h_tokens,
            ),
            finish_reason=stop_reason,
            latency_ms=latency_ms,
            request_id=request_id,
        )


class AnthropicKeyValidator(BYOKKeyValidator):
    """Non-billable Anthropic API-key validator using `GET /v1/models`."""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: ProviderHttpTimeout | None = None,
    ) -> None:
        self._transport = transport
        self._timeout = timeout or ProviderHttpTimeout(connect=5.0, read=10.0, write=5.0, pool=5.0)

    async def validate_key(
        self,
        *,
        provider: str,
        api_key: SecretStr,
    ) -> BYOKValidationResult:
        raw_key = api_key.get_secret_value().strip()
        if not raw_key:
            return BYOKValidationResult(
                status=BYOKValidationStatus.INVALID,
                message="Anthropic API key must not be empty.",
            )

        headers = {
            "x-api-key": raw_key,
            "anthropic-version": ANTHROPIC_VERSION,
        }
        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                timeout=self._timeout.to_httpx_timeout(),
                follow_redirects=False,
            ) as client:
                response = await client.get(ANTHROPIC_MODELS_URL, headers=headers)
        except httpx.TimeoutException:
            return BYOKValidationResult(
                status=BYOKValidationStatus.TIMEOUT,
                message="Anthropic key validation timed out.",
            )
        except httpx.HTTPError:
            return BYOKValidationResult(
                status=BYOKValidationStatus.PROVIDER_UNAVAILABLE,
                message="Unable to reach Anthropic to validate the API key.",
            )

        status_code = response.status_code
        if status_code == 200:
            try:
                body = response.json()
            except Exception:
                return BYOKValidationResult(
                    status=BYOKValidationStatus.PROVIDER_UNAVAILABLE,
                    message="Anthropic returned an unreadable validation response.",
                )
            if isinstance(body, dict) and isinstance(body.get("data"), list):
                return BYOKValidationResult(
                    status=BYOKValidationStatus.VALID,
                    message="Anthropic API key validated.",
                )
            return BYOKValidationResult(
                status=BYOKValidationStatus.PROVIDER_UNAVAILABLE,
                message="Anthropic returned an unexpected validation response structure.",
            )
        if status_code == 401:
            return BYOKValidationResult(
                status=BYOKValidationStatus.INVALID,
                message="Anthropic rejected the API key as invalid.",
            )
        if status_code == 403:
            return BYOKValidationResult(
                status=BYOKValidationStatus.INVALID,
                message="Anthropic API key lacks required permissions.",
            )
        if status_code == 429:
            return BYOKValidationResult(
                status=BYOKValidationStatus.RATE_LIMITED,
                message="Anthropic rate limit or quota restriction encountered during validation.",
            )
        return BYOKValidationResult(
            status=BYOKValidationStatus.PROVIDER_UNAVAILABLE,
            message="Anthropic validation service returned an unexpected error.",
        )


def register_anthropic_validator(
    registry: BYOKValidatorRegistry,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: ProviderHttpTimeout | None = None,
) -> None:
    """Register `AnthropicKeyValidator` for the `claude` provider in `registry`."""
    registry.register("claude", AnthropicKeyValidator(transport=transport, timeout=timeout))
