"""OpenAI BYOK LLM provider adapter and non-billable API-key validator.

Uses direct asynchronous HTTP (`httpx`) via the shared `http_transport` foundation:
- Chat Completions: `POST https://api.openai.com/v1/chat/completions`
- Key Validation:   `GET  https://api.openai.com/v1/models` (non-billable metadata check)

Security invariants:
- Fixed official HTTPS endpoints only (no user-supplied base URLs or arbitrary headers).
- API keys are never logged, echoed, cached globally, or included in exceptions.
- No automatic retries and no redirects (`follow_redirects=False` on validator).
- `asyncio.CancelledError` is always propagated untouched.
"""

from __future__ import annotations

import json
import logging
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
)
from app.services.llm.base import LLMUsage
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

OPENAI_CHAT_COMPLETIONS_URL = "https://api.openai.com/v1/chat/completions"
OPENAI_MODELS_URL = "https://api.openai.com/v1/models"
OPENAI_REQUEST_ID_HEADERS: tuple[str, ...] = ("x-request-id",)


def _malformed_response_error(message: str, *, request_id: str | None = None, latency_ms: int = 0) -> ClassifiedProviderError:
    return ClassifiedProviderError(
        message,
        category=ProviderErrorCategory.MALFORMED_RESPONSE,
        status_code=200,
        is_definite_rejection=False,
        request_id=request_id,
        latency_ms=latency_ms,
    )


class OpenAIProvider(BaseLLMProvider):
    """OpenAI Chat Completions BYOK provider adapter."""

    provider_name: str = "openai"

    def __init__(
        self,
        api_key: str,
        model_name: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        clean_key = (api_key or "").strip()
        if not clean_key:
            raise LLMConfigurationError("OpenAI API key must be non-empty.")
        clean_model = (model_name or "").strip()
        if not clean_model:
            raise LLMConfigurationError("OpenAI model_name must be non-empty.")

        self.model_name = clean_model
        self._api_key = clean_key
        self._transport = transport

    def __repr__(self) -> str:
        return f"OpenAIProvider(model_name={self.model_name!r})"

    async def generate_reply(
        self,
        messages: list[LLMMessage],
        system_prompt: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 1000,
        timeout_seconds: float = 10.0,
    ) -> LLMResponse:
        request_body = self._build_request_body(messages, system_prompt, temperature, max_tokens)
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        timeout = ProviderHttpTimeout(
            connect=5.0,
            read=timeout_seconds,
            write=10.0,
            pool=5.0,
        )

        payload, meta = await post_json_with_sanitized_errors(
            provider_name=self.provider_name,
            url=OPENAI_CHAT_COMPLETIONS_URL,
            headers=headers,
            json_body=request_body,
            timeout=timeout,
            request_id_headers=OPENAI_REQUEST_ID_HEADERS,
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
        request_body["stream_options"] = {"include_usage": True}
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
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
        finish_reason: str | None = None
        usage: LLMUsage | None = None
        saw_done = False

        async with aclosing(
            stream_sse_post(
                provider_name=self.provider_name,
                url=OPENAI_CHAT_COMPLETIONS_URL,
                headers=headers,
                json_body=request_body,
                timeout=timeout,
                request_id_headers=OPENAI_REQUEST_ID_HEADERS,
                rate_limit_is_definite=False,
                transport=self._transport,
            )
        ) as sse_stream:
            async for _event_name, data, meta in sse_stream:
                last_latency_ms = meta.latency_ms
                request_id = request_id or meta.request_id

                if data.strip() == "[DONE]":
                    saw_done = True
                    break

                try:
                    chunk = json.loads(data)
                except Exception:
                    raise _malformed_response_error(
                        "OpenAI stream emitted invalid JSON event; outcome is ambiguous.",
                        request_id=request_id,
                        latency_ms=last_latency_ms,
                    ) from None

                if not isinstance(chunk, dict):
                    raise _malformed_response_error(
                        "OpenAI stream emitted non-object JSON event; outcome is ambiguous.",
                        request_id=request_id,
                        latency_ms=last_latency_ms,
                    )

                if "error" in chunk:
                    raise ClassifiedProviderError(
                        "OpenAI returned an error event during streaming; outcome is ambiguous.",
                        category=ProviderErrorCategory.SERVER_ERROR,
                        status_code=200,
                        is_definite_rejection=False,
                        request_id=request_id,
                        latency_ms=last_latency_ms,
                    )

                raw_id = chunk.get("id")
                if request_id is None and isinstance(raw_id, str) and raw_id.strip():
                    request_id = raw_id.strip()

                raw_model = chunk.get("model")
                if isinstance(raw_model, str) and raw_model.strip():
                    returned_model = raw_model.strip()

                raw_usage = chunk.get("usage")
                if raw_usage is not None:
                    if not isinstance(raw_usage, dict):
                        raise _malformed_response_error(
                            "OpenAI stream usage is not an object; outcome is ambiguous.",
                            request_id=request_id,
                            latency_ms=last_latency_ms,
                        )
                    usage = self._parse_usage(raw_usage, request_id=request_id, latency_ms=last_latency_ms)

                choices = chunk.get("choices")
                if choices is not None:
                    if not isinstance(choices, list):
                        raise _malformed_response_error(
                            "OpenAI stream 'choices' is not a list; outcome is ambiguous.",
                            request_id=request_id,
                            latency_ms=last_latency_ms,
                        )
                    if choices:
                        first_choice = choices[0]
                        if not isinstance(first_choice, dict):
                            raise _malformed_response_error(
                                "OpenAI stream 'choices[0]' is not an object; outcome is ambiguous.",
                                request_id=request_id,
                                latency_ms=last_latency_ms,
                            )
                        raw_finish = first_choice.get("finish_reason")
                        if raw_finish is not None:
                            if not isinstance(raw_finish, str) or not raw_finish.strip():
                                raise _malformed_response_error(
                                    "OpenAI stream 'finish_reason' is invalid; outcome is ambiguous.",
                                    request_id=request_id,
                                    latency_ms=last_latency_ms,
                                )
                            finish_reason = raw_finish.strip()

                        delta = first_choice.get("delta")
                        if delta is not None:
                            if not isinstance(delta, dict):
                                raise _malformed_response_error(
                                    "OpenAI stream 'delta' is not an object; outcome is ambiguous.",
                                    request_id=request_id,
                                    latency_ms=last_latency_ms,
                                )
                            content_piece = delta.get("content")
                            if content_piece is not None:
                                if not isinstance(content_piece, str):
                                    raise _malformed_response_error(
                                        "OpenAI stream 'delta.content' is not a string; outcome is ambiguous.",
                                        request_id=request_id,
                                        latency_ms=last_latency_ms,
                                    )
                                if content_piece:
                                    yield LLMStreamEvent(
                                        type="text_delta",
                                        text=content_piece,
                                        model=returned_model,
                                        request_id=request_id,
                                    )

        if not saw_done:
            raise _malformed_response_error(
                "OpenAI stream ended before '[DONE]'; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=last_latency_ms,
            )

        yield LLMStreamEvent(
            type="done",
            model=returned_model,
            usage=usage,
            finish_reason=finish_reason,
            latency_ms=last_latency_ms,
            request_id=request_id,
        )

    def _parse_usage(
        self,
        raw_usage: dict[str, Any],
        *,
        request_id: str | None = None,
        latency_ms: int = 0,
    ) -> LLMUsage:
        prompt_tokens = raw_usage.get("prompt_tokens")
        completion_tokens = raw_usage.get("completion_tokens")
        total_tokens = raw_usage.get("total_tokens")

        for field_name, value in (
            ("prompt_tokens", prompt_tokens),
            ("completion_tokens", completion_tokens),
            ("total_tokens", total_tokens),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise _malformed_response_error(
                    f"OpenAI usage.{field_name} is not an integer ({type(value).__name__}); outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            if value < 0:
                raise _malformed_response_error(
                    f"OpenAI usage.{field_name} is negative ({value}); outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )

        cached_tokens = 0
        prompt_details = raw_usage.get("prompt_tokens_details")
        if prompt_details is not None:
            if not isinstance(prompt_details, dict):
                raise _malformed_response_error(
                    "OpenAI usage.prompt_tokens_details is not an object; outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            raw_cached = prompt_details.get("cached_tokens")
            if raw_cached is not None:
                if isinstance(raw_cached, bool) or not isinstance(raw_cached, int):
                    raise _malformed_response_error(
                        f"OpenAI usage.prompt_tokens_details.cached_tokens is not an integer ({type(raw_cached).__name__}); outcome is ambiguous.",
                        request_id=request_id,
                        latency_ms=latency_ms,
                    )
                if raw_cached < 0:
                    raise _malformed_response_error(
                        f"OpenAI usage.prompt_tokens_details.cached_tokens is negative ({raw_cached}); outcome is ambiguous.",
                        request_id=request_id,
                        latency_ms=latency_ms,
                    )
                if raw_cached > prompt_tokens:
                    raise _malformed_response_error(
                        f"OpenAI usage.prompt_tokens_details.cached_tokens ({raw_cached}) exceeds prompt_tokens ({prompt_tokens}); outcome is ambiguous.",
                        request_id=request_id,
                        latency_ms=latency_ms,
                    )
                cached_tokens = raw_cached

        expected_total = prompt_tokens + completion_tokens
        if total_tokens != expected_total:
            logger.warning(
                "OpenAI usage total_tokens=%d does not equal prompt_tokens=%d + completion_tokens=%d (expected %d); using reported values.",
                total_tokens,
                prompt_tokens,
                completion_tokens,
                expected_total,
            )

        return LLMUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cached_prompt_tokens=cached_tokens,
        )

    def _build_request_body(
        self,
        messages: list[LLMMessage],
        system_prompt: str | None,
        temperature: float,
        max_tokens: int,
    ) -> dict[str, Any]:
        api_messages: list[dict[str, str]] = []
        if system_prompt:
            api_messages.append({"role": "system", "content": system_prompt})
        for msg in messages:
            api_messages.append({"role": msg.role, "content": msg.content})
        return {
            "model": self.model_name,
            "messages": api_messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }

    def _parse_response(
        self,
        response_json: dict[str, Any],
        latency_ms: int,
        *,
        header_request_id: str | None = None,
    ) -> LLMResponse:
        raw_id = response_json.get("id")
        body_request_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else None
        request_id = header_request_id or body_request_id

        raw_model = response_json.get("model")
        if not isinstance(raw_model, str) or not raw_model.strip():
            raise _malformed_response_error(
                "OpenAI response missing valid 'model'; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=latency_ms,
            )
        returned_model = raw_model.strip()

        choices = response_json.get("choices")
        if not isinstance(choices, list) or len(choices) == 0:
            raise _malformed_response_error(
                "OpenAI response missing 'choices'; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=latency_ms,
            )

        first_choice = choices[0]
        if not isinstance(first_choice, dict):
            raise _malformed_response_error(
                "OpenAI response 'choices[0]' is not an object; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=latency_ms,
            )

        message = first_choice.get("message")
        if not isinstance(message, dict):
            raise _malformed_response_error(
                "OpenAI response 'choices[0].message' is missing or not an object; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=latency_ms,
            )

        content = message.get("content")
        if not isinstance(content, str):
            raise _malformed_response_error(
                "OpenAI response 'choices[0].message.content' is missing or not a string; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=latency_ms,
            )

        raw_finish = first_choice.get("finish_reason")
        if not isinstance(raw_finish, str) or not raw_finish.strip():
            raise _malformed_response_error(
                "OpenAI response missing valid 'choices[0].finish_reason'; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=latency_ms,
            )
        finish_reason = raw_finish.strip()

        raw_usage = response_json.get("usage")
        if not isinstance(raw_usage, dict):
            raise _malformed_response_error(
                "OpenAI response missing 'usage'; cannot safely account for token costs; outcome is ambiguous.",
                request_id=request_id,
                latency_ms=latency_ms,
            )

        usage = self._parse_usage(raw_usage, request_id=request_id, latency_ms=latency_ms)

        return LLMResponse(
            content=content,
            model=returned_model,
            usage=usage,
            finish_reason=finish_reason,
            latency_ms=latency_ms,
            request_id=request_id,
        )


class OpenAIKeyValidator(BYOKKeyValidator):
    """Non-billable OpenAI API-key validator using `GET /v1/models`."""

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
                message="OpenAI API key must not be empty.",
            )

        headers = {"Authorization": f"Bearer {raw_key}"}
        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                timeout=self._timeout.to_httpx_timeout(),
                follow_redirects=False,
            ) as client:
                response = await client.get(OPENAI_MODELS_URL, headers=headers)
        except httpx.TimeoutException:
            return BYOKValidationResult(
                status=BYOKValidationStatus.TIMEOUT,
                message="OpenAI key validation timed out.",
            )
        except httpx.HTTPError:
            return BYOKValidationResult(
                status=BYOKValidationStatus.PROVIDER_UNAVAILABLE,
                message="Unable to reach OpenAI to validate the API key.",
            )

        status_code = response.status_code
        if status_code == 200:
            try:
                body = response.json()
            except Exception:
                return BYOKValidationResult(
                    status=BYOKValidationStatus.PROVIDER_UNAVAILABLE,
                    message="OpenAI returned an unreadable validation response.",
                )
            if isinstance(body, dict) and isinstance(body.get("data"), list):
                return BYOKValidationResult(
                    status=BYOKValidationStatus.VALID,
                    message="OpenAI API key validated.",
                )
            return BYOKValidationResult(
                status=BYOKValidationStatus.PROVIDER_UNAVAILABLE,
                message="OpenAI returned an unexpected validation response structure.",
            )
        if status_code == 401:
            return BYOKValidationResult(
                status=BYOKValidationStatus.INVALID,
                message="OpenAI rejected the API key as invalid.",
            )
        if status_code == 403:
            return BYOKValidationResult(
                status=BYOKValidationStatus.INVALID,
                message="OpenAI API key lacks required permissions.",
            )
        if status_code == 429:
            return BYOKValidationResult(
                status=BYOKValidationStatus.RATE_LIMITED,
                message="OpenAI rate limit or quota restriction encountered during validation.",
            )
        return BYOKValidationResult(
            status=BYOKValidationStatus.PROVIDER_UNAVAILABLE,
            message="OpenAI validation service returned an unexpected error.",
        )


def register_openai_validator(
    registry: BYOKValidatorRegistry,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: ProviderHttpTimeout | None = None,
) -> None:
    """Register `OpenAIKeyValidator` for the `openai` provider in `registry`."""
    registry.register("openai", OpenAIKeyValidator(transport=transport, timeout=timeout))
