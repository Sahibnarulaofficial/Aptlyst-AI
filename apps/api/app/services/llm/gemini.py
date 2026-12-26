"""Google Gemini BYOK LLM provider adapter and non-billable API-key validator.

Uses direct asynchronous HTTP (`httpx`) via the shared `http_transport` foundation:
- Content generation: `POST https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent`
- Key validation:     `GET  https://generativelanguage.googleapis.com/v1beta/models` (non-billable)

Security invariants:
- API key is transmitted EXCLUSIVELY in the `x-goog-api-key` HTTP header — NEVER in
  URL query parameters, URL paths, request bodies, logs, exceptions, or diagnostics.
- Model IDs are validated against a strict allowlist pattern to prevent URL path/query injection.
- Fixed official Google API host only (no user-supplied base URLs or arbitrary headers).
- Zero automatic retries and `follow_redirects=False` on validator requests.
- `asyncio.CancelledError` is always propagated untouched.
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

GEMINI_API_BASE_URL = "https://generativelanguage.googleapis.com"
GEMINI_MODELS_URL = f"{GEMINI_API_BASE_URL}/v1beta/models"
GEMINI_REQUEST_ID_HEADERS: tuple[str, ...] = ("x-request-id", "x-goog-request-id")

_SAFE_MODEL_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFETY_BLOCK_FINISH_REASONS: frozenset[str] = frozenset(
    {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"}
)
_ALLOWED_THINKING_LEVELS: frozenset[str] = frozenset(
    {"minimal", "low", "medium", "high", "xhigh"}
)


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


class GeminiProvider(BaseLLMProvider):
    """Google Gemini REST (`generateContent`) BYOK provider adapter."""

    provider_name: str = "gemini"

    def __init__(
        self,
        api_key: str,
        model_name: str,
        *,
        thinking_level: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        clean_key = (api_key or "").strip()
        if not clean_key:
            raise LLMConfigurationError("Gemini API key must be non-empty.")
        clean_model = (model_name or "").strip()
        if not clean_model or not _SAFE_MODEL_PATTERN.match(clean_model):
            raise LLMConfigurationError("Gemini model_name is missing or contains unsafe characters.")

        clean_thinking: str | None = None
        if thinking_level is not None:
            norm_thinking = thinking_level.strip().lower()
            if norm_thinking not in _ALLOWED_THINKING_LEVELS:
                raise LLMConfigurationError(
                    f"Unsupported Gemini thinking_level '{thinking_level}'. "
                    f"Allowed: {sorted(_ALLOWED_THINKING_LEVELS)}."
                )
            clean_thinking = norm_thinking

        self.model_name = clean_model
        self.thinking_level = clean_thinking
        self._api_key = clean_key
        self._transport = transport

    def __repr__(self) -> str:
        return f"GeminiProvider(model_name={self.model_name!r})"

    async def generate_reply(
        self,
        messages: list[LLMMessage],
        system_prompt: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 1000,
        timeout_seconds: float = 10.0,
    ) -> LLMResponse:
        request_body = self._build_request_body(messages, system_prompt, temperature, max_tokens)
        url = f"{GEMINI_API_BASE_URL}/v1beta/models/{self.model_name}:generateContent"
        # API key exclusively in header — NEVER in URL query parameters.
        headers = {
            "x-goog-api-key": self._api_key,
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
            url=url,
            headers=headers,
            json_body=request_body,
            timeout=timeout,
            request_id_headers=GEMINI_REQUEST_ID_HEADERS,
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
        url = f"{GEMINI_API_BASE_URL}/v1beta/models/{self.model_name}:streamGenerateContent?alt=sse"
        headers = {
            "x-goog-api-key": self._api_key,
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
        saw_any_event = False

        async with aclosing(
            stream_sse_post(
                provider_name=self.provider_name,
                url=url,
                headers=headers,
                json_body=request_body,
                timeout=timeout,
                request_id_headers=GEMINI_REQUEST_ID_HEADERS,
                rate_limit_is_definite=False,
                transport=self._transport,
            )
        ) as sse_stream:
            async for _event_name, data, meta in sse_stream:
                saw_any_event = True
                last_latency_ms = meta.latency_ms
                request_id = meta.request_id

                try:
                    chunk = json.loads(data)
                except Exception:
                    raise _malformed_response_error(
                        "Gemini stream emitted invalid JSON event; outcome is ambiguous.",
                        request_id=request_id,
                        latency_ms=last_latency_ms,
                    ) from None

                if not isinstance(chunk, dict):
                    raise _malformed_response_error(
                        "Gemini stream emitted non-object JSON event; outcome is ambiguous.",
                        request_id=request_id,
                        latency_ms=last_latency_ms,
                    )

                if "error" in chunk:
                    raise ClassifiedProviderError(
                        "Gemini returned an error event during streaming; outcome is ambiguous.",
                        category=ProviderErrorCategory.SERVER_ERROR,
                        status_code=200,
                        is_definite_rejection=False,
                        request_id=request_id,
                        latency_ms=last_latency_ms,
                    )

                prompt_feedback = chunk.get("promptFeedback")
                if isinstance(prompt_feedback, dict) and prompt_feedback.get("blockReason"):
                    raise ClassifiedProviderError(
                        "Gemini blocked the prompt due to safety policy; outcome is ambiguous.",
                        category=ProviderErrorCategory.INVALID_REQUEST,
                        status_code=200,
                        is_definite_rejection=False,
                        request_id=request_id,
                        latency_ms=last_latency_ms,
                    )

                raw_model = chunk.get("modelVersion")
                if isinstance(raw_model, str) and raw_model.strip():
                    returned_model = raw_model.strip()

                raw_usage = chunk.get("usageMetadata")
                if raw_usage is not None:
                    if not isinstance(raw_usage, dict):
                        raise _malformed_response_error(
                            "Gemini stream usageMetadata is not an object; outcome is ambiguous.",
                            request_id=request_id,
                            latency_ms=last_latency_ms,
                        )
                    usage = self._parse_usage_metadata(
                        raw_usage,
                        request_id=request_id,
                        latency_ms=last_latency_ms,
                    )

                candidates = chunk.get("candidates")
                if candidates is not None:
                    if not isinstance(candidates, list):
                        raise _malformed_response_error(
                            "Gemini stream 'candidates' is not a list; outcome is ambiguous.",
                            request_id=request_id,
                            latency_ms=last_latency_ms,
                        )
                    if candidates:
                        first = candidates[0]
                        if not isinstance(first, dict):
                            raise _malformed_response_error(
                                "Gemini stream 'candidates[0]' is not an object; outcome is ambiguous.",
                                request_id=request_id,
                                latency_ms=last_latency_ms,
                            )
                        raw_finish = first.get("finishReason")
                        if raw_finish is not None:
                            if not isinstance(raw_finish, str) or not raw_finish.strip():
                                raise _malformed_response_error(
                                    "Gemini stream 'finishReason' is invalid; outcome is ambiguous.",
                                    request_id=request_id,
                                    latency_ms=last_latency_ms,
                                )
                            finish_reason = raw_finish.strip()
                            if finish_reason.upper() in _SAFETY_BLOCK_FINISH_REASONS:
                                raise ClassifiedProviderError(
                                    "Gemini blocked the completion due to safety policy; outcome is ambiguous.",
                                    category=ProviderErrorCategory.INVALID_REQUEST,
                                    status_code=200,
                                    is_definite_rejection=False,
                                    request_id=request_id,
                                    latency_ms=last_latency_ms,
                                )

                        content_obj = first.get("content")
                        if content_obj is not None:
                            if not isinstance(content_obj, dict):
                                raise _malformed_response_error(
                                    "Gemini stream 'content' is not an object; outcome is ambiguous.",
                                    request_id=request_id,
                                    latency_ms=last_latency_ms,
                                )
                            parts = content_obj.get("parts")
                            if parts is not None:
                                if not isinstance(parts, list):
                                    raise _malformed_response_error(
                                        "Gemini stream 'content.parts' is not a list; outcome is ambiguous.",
                                        request_id=request_id,
                                        latency_ms=last_latency_ms,
                                    )
                                for part in parts:
                                    if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"]:
                                        yield LLMStreamEvent(
                                            type="text_delta",
                                            text=part["text"],
                                            model=returned_model,
                                            request_id=request_id,
                                        )

        if not saw_any_event or finish_reason is None:
            raise _malformed_response_error(
                "Gemini stream ended before a terminal finishReason; outcome is ambiguous.",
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

    def _parse_usage_metadata(
        self,
        raw_usage: dict[str, Any],
        *,
        request_id: str | None = None,
        latency_ms: int = 0,
    ) -> LLMUsage:
        prompt_tokens = raw_usage.get("promptTokenCount")
        completion_tokens = raw_usage.get("candidatesTokenCount")
        total_tokens = raw_usage.get("totalTokenCount")

        for field_name, value in (
            ("promptTokenCount", prompt_tokens),
            ("candidatesTokenCount", completion_tokens),
            ("totalTokenCount", total_tokens),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise _malformed_response_error(
                    f"Gemini usageMetadata.{field_name} is not an integer ({type(value).__name__}); outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            if value < 0:
                raise _malformed_response_error(
                    f"Gemini usageMetadata.{field_name} is negative ({value}); outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )

        cached_tokens = 0
        raw_cached = raw_usage.get("cachedContentTokenCount")
        if raw_cached is not None:
            if isinstance(raw_cached, bool) or not isinstance(raw_cached, int):
                raise _malformed_response_error(
                    f"Gemini usageMetadata.cachedContentTokenCount is not an integer ({type(raw_cached).__name__}); outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            if raw_cached < 0:
                raise _malformed_response_error(
                    f"Gemini usageMetadata.cachedContentTokenCount is negative ({raw_cached}); outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            if raw_cached > prompt_tokens:
                raise _malformed_response_error(
                    f"Gemini usageMetadata.cachedContentTokenCount ({raw_cached}) exceeds promptTokenCount ({prompt_tokens}); outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            cached_tokens = raw_cached

        thinking_tokens = 0
        raw_thoughts = raw_usage.get("thoughtsTokenCount")
        if raw_thoughts is not None:
            if isinstance(raw_thoughts, bool) or not isinstance(raw_thoughts, int):
                raise _malformed_response_error(
                    f"Gemini usageMetadata.thoughtsTokenCount is not an integer ({type(raw_thoughts).__name__}); outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            if raw_thoughts < 0:
                raise _malformed_response_error(
                    f"Gemini usageMetadata.thoughtsTokenCount is negative ({raw_thoughts}); outcome is ambiguous.",
                    request_id=request_id,
                    latency_ms=latency_ms,
                )
            thinking_tokens = raw_thoughts

        expected_nested_total = prompt_tokens + completion_tokens
        expected_separate_total = prompt_tokens + completion_tokens + thinking_tokens
        if total_tokens not in (expected_nested_total, expected_separate_total):
            logger.warning(
                "Gemini usage totalTokenCount=%d does not equal promptTokenCount=%d + candidatesTokenCount=%d (+ thoughtsTokenCount=%d); using reported values.",
                total_tokens,
                prompt_tokens,
                completion_tokens,
                thinking_tokens,
            )

        return LLMUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cached_prompt_tokens=cached_tokens,
            thinking_tokens=thinking_tokens,
        )

    def _build_request_body(
        self,
        messages: list[LLMMessage],
        system_prompt: str | None,
        temperature: float,
        max_tokens: int,
    ) -> dict[str, Any]:
        system_parts: list[dict[str, str]] = []
        if system_prompt:
            system_parts.append({"text": system_prompt})

        contents: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "system":
                system_parts.append({"text": msg.content})
                continue
            role = "model" if msg.role == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": msg.content}]})

        generation_config: dict[str, Any] = {
            "temperature": temperature,
            "maxOutputTokens": max_tokens,
        }
        if self.thinking_level is not None:
            generation_config["thinkingConfig"] = {"thinkingLevel": self.thinking_level}

        body: dict[str, Any] = {
            "contents": contents,
            "generationConfig": generation_config,
        }
        if system_parts:
            body["systemInstruction"] = {"parts": system_parts}
        return body

    def _parse_response(
        self,
        response_json: dict[str, Any],
        latency_ms: int,
        *,
        header_request_id: str | None = None,
    ) -> LLMResponse:
        # 1. Check promptFeedback block before candidates (never turn block into empty success)
        prompt_feedback = response_json.get("promptFeedback")
        if isinstance(prompt_feedback, dict) and prompt_feedback.get("blockReason"):
            raise ClassifiedProviderError(
                "Gemini blocked the prompt due to safety policy; outcome is ambiguous.",
                category=ProviderErrorCategory.INVALID_REQUEST,
                status_code=200,
                is_definite_rejection=False,
                request_id=header_request_id,
                latency_ms=latency_ms,
            )

        # 2. Extract modelVersion (never fabricate model identifier)
        raw_model = response_json.get("modelVersion")
        if not isinstance(raw_model, str) or not raw_model.strip():
            raise _malformed_response_error(
                "Gemini response missing valid 'modelVersion'; outcome is ambiguous.",
                request_id=header_request_id,
                latency_ms=latency_ms,
            )
        returned_model = raw_model.strip()

        # 3. Extract candidates
        candidates = response_json.get("candidates")
        if not isinstance(candidates, list) or len(candidates) == 0:
            raise _malformed_response_error(
                "Gemini response missing 'candidates'; outcome is ambiguous.",
                request_id=header_request_id,
                latency_ms=latency_ms,
            )

        first = candidates[0]
        if not isinstance(first, dict):
            raise _malformed_response_error(
                "Gemini response 'candidates[0]' is not an object; outcome is ambiguous.",
                request_id=header_request_id,
                latency_ms=latency_ms,
            )

        raw_finish = first.get("finishReason")
        if not isinstance(raw_finish, str) or not raw_finish.strip():
            raise _malformed_response_error(
                "Gemini response missing valid 'candidates[0].finishReason'; outcome is ambiguous.",
                request_id=header_request_id,
                latency_ms=latency_ms,
            )
        finish_reason = raw_finish.strip()

        if finish_reason.upper() in _SAFETY_BLOCK_FINISH_REASONS:
            raise ClassifiedProviderError(
                "Gemini blocked the completion due to safety policy; outcome is ambiguous.",
                category=ProviderErrorCategory.INVALID_REQUEST,
                status_code=200,
                is_definite_rejection=False,
                request_id=header_request_id,
                latency_ms=latency_ms,
            )

        content_obj = first.get("content")
        if not isinstance(content_obj, dict):
            raise _malformed_response_error(
                "Gemini response 'candidates[0].content' is missing or not an object; outcome is ambiguous.",
                request_id=header_request_id,
                latency_ms=latency_ms,
            )

        parts = content_obj.get("parts")
        if not isinstance(parts, list) or len(parts) == 0:
            raise _malformed_response_error(
                "Gemini response 'candidates[0].content.parts' is missing or empty; outcome is ambiguous.",
                request_id=header_request_id,
                latency_ms=latency_ms,
            )

        text_chunks: list[str] = []
        for part in parts:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                text_chunks.append(part["text"])
        if not text_chunks:
            raise _malformed_response_error(
                "Gemini response contains no supported text parts; outcome is ambiguous.",
                request_id=header_request_id,
                latency_ms=latency_ms,
            )
        content_text = "".join(text_chunks)

        # 4. Extract and validate usageMetadata
        raw_usage = response_json.get("usageMetadata")
        if not isinstance(raw_usage, dict):
            raise _malformed_response_error(
                "Gemini response missing 'usageMetadata'; cannot safely account for token costs; outcome is ambiguous.",
                request_id=header_request_id,
                latency_ms=latency_ms,
            )

        usage = self._parse_usage_metadata(
            raw_usage,
            request_id=header_request_id,
            latency_ms=latency_ms,
        )

        return LLMResponse(
            content=content_text,
            model=returned_model,
            usage=usage,
            finish_reason=finish_reason,
            latency_ms=latency_ms,
            request_id=header_request_id,
        )


class GeminiKeyValidator(BYOKKeyValidator):
    """Non-billable Google Gemini API-key validator using `GET /v1beta/models`."""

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
                message="Gemini API key must not be empty.",
            )

        headers = {"x-goog-api-key": raw_key}
        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                timeout=self._timeout.to_httpx_timeout(),
                follow_redirects=False,
            ) as client:
                response = await client.get(GEMINI_MODELS_URL, headers=headers)
        except httpx.TimeoutException:
            return BYOKValidationResult(
                status=BYOKValidationStatus.TIMEOUT,
                message="Gemini key validation timed out.",
            )
        except httpx.HTTPError:
            return BYOKValidationResult(
                status=BYOKValidationStatus.PROVIDER_UNAVAILABLE,
                message="Unable to reach Gemini to validate the API key.",
            )

        status_code = response.status_code
        if status_code == 200:
            try:
                body = response.json()
            except Exception:
                return BYOKValidationResult(
                    status=BYOKValidationStatus.PROVIDER_UNAVAILABLE,
                    message="Gemini returned an unreadable validation response.",
                )
            if isinstance(body, dict) and isinstance(body.get("models"), list):
                return BYOKValidationResult(
                    status=BYOKValidationStatus.VALID,
                    message="Gemini API key validated.",
                )
            return BYOKValidationResult(
                status=BYOKValidationStatus.PROVIDER_UNAVAILABLE,
                message="Gemini returned an unexpected validation response structure.",
            )
        if status_code == 401:
            return BYOKValidationResult(
                status=BYOKValidationStatus.INVALID,
                message="Gemini rejected the API key as invalid.",
            )
        if status_code == 403:
            return BYOKValidationResult(
                status=BYOKValidationStatus.INVALID,
                message="Gemini API key lacks required permissions.",
            )
        if status_code == 429:
            return BYOKValidationResult(
                status=BYOKValidationStatus.RATE_LIMITED,
                message="Gemini rate limit or quota restriction encountered during validation.",
            )
        return BYOKValidationResult(
            status=BYOKValidationStatus.PROVIDER_UNAVAILABLE,
            message="Gemini validation service returned an unexpected error.",
        )


def register_gemini_validator(
    registry: BYOKValidatorRegistry,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: ProviderHttpTimeout | None = None,
) -> None:
    """Register `GeminiKeyValidator` for the `gemini` provider in `registry`."""
    registry.register("gemini", GeminiKeyValidator(transport=transport, timeout=timeout))
