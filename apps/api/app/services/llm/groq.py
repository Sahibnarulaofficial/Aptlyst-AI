"""Groq LLM provider adapter using direct asynchronous HTTP (httpx).

Implements BaseLLMProvider for the Groq-hosted OpenAI-compatible Chat
Completions endpoint.  Runs entirely offline in tests via httpx.MockTransport.

Security guarantees:
- API key is never logged, echoed, or included in exception messages.
- Prompt content (messages, system prompt) is never logged at any level.
- Raw upstream response bodies are never logged.
- Sanitised exception messages contain only provider-safe metadata.
"""

import logging
import time
from typing import Any

import httpx

from app.services.llm.base import (
    BaseLLMProvider,
    LLMConfigurationError,
    LLMMessage,
    LLMProviderError,
    LLMResponse,
    LLMTimeoutError,
    LLMUsage,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Provider constants
# ---------------------------------------------------------------------------
GROQ_CHAT_COMPLETIONS_URL = "https://api.groq.com/openai/v1/chat/completions"

# HTTP status codes that constitute a *definite* rejection: the request was
# refused before any generation occurred, so no billable cost was incurred.
_DEFINITE_REJECTION_STATUS_CODES: frozenset[int] = frozenset(
    {400, 401, 403, 404, 413, 422}
)

# HTTP 429 is NOT unconditionally a definite rejection on Groq.
# Groq may begin processing before hitting a mid-stream rate limit.
# We therefore treat 429 as an ambiguous outcome (reservation is preserved).
# If your Groq account returns a documented guarantee that 429 always precedes
# processing, re-classify here and add a targeted test.
_AMBIGUOUS_RATE_LIMIT_STATUS_CODES: frozenset[int] = frozenset({429})


class GroqProvider(BaseLLMProvider):
    """Groq-hosted OpenAI-compatible LLM provider adapter.

    Attributes:
        provider_name: Stable provider identifier used by Stage 3B.2 attribution.
        model_name: The exact Groq model ID in use.
    """

    provider_name: str = "groq"

    def __init__(
        self,
        api_key: str,
        model_name: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Initialise the Groq provider.

        Args:
            api_key: Plain-text Groq API key (retrieved from SecretStr.get_secret_value()).
            model_name: Exact Groq model ID (e.g. 'openai/gpt-oss-120b').
            transport: Optional httpx transport override for offline testing.

        Raises:
            LLMConfigurationError: If api_key or model_name is missing/empty.
        """
        api_key = (api_key or "").strip()
        if not api_key:
            raise LLMConfigurationError(
                "Groq API key must be non-empty. Set GROQ_API_KEY in your environment."
            )
        model_name = (model_name or "").strip()
        if not model_name:
            raise LLMConfigurationError(
                "Groq model_name must be non-empty. Set LLM_MODEL in your environment."
            )

        self.model_name = model_name
        # Store the key privately; never expose it via __repr__, __str__, or logging.
        self._api_key = api_key
        self._transport = transport

    async def generate_reply(
        self,
        messages: list[LLMMessage],
        system_prompt: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 1000,
        timeout_seconds: float = 10.0,
    ) -> LLMResponse:
        """Generate a completion via Groq's OpenAI-compatible endpoint.

        Args:
            messages: Chronological conversation turns (user and assistant).
            system_prompt: Optional chatbot instructions prepended as a system turn.
            temperature: Sampling temperature (0.0 to 1.0).
            max_tokens: Hard ceiling on generated output tokens.
            timeout_seconds: Total allowed wall-clock time for the network call.

        Returns:
            LLMResponse: Structured response with content, usage, and metadata.

        Raises:
            LLMConfigurationError: Provider or model is misconfigured.
            LLMTimeoutError: Request timed out after reaching Groq (ambiguous liability).
            LLMProviderError: Upstream error; is_definite_rejection indicates liability.
        """
        request_body = self._build_request_body(messages, system_prompt, temperature, max_tokens)

        timeout = httpx.Timeout(
            connect=5.0,
            read=timeout_seconds,
            write=10.0,
            pool=5.0,
        )
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        start_time = time.monotonic()

        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                timeout=timeout,
            ) as client:
                response = await client.post(
                    GROQ_CHAT_COMPLETIONS_URL,
                    headers=headers,
                    json=request_body,
                )
        except httpx.ConnectTimeout:
            # Connect timeout: request never reached the provider — definite rejection.
            raise LLMProviderError(
                "Connection to Groq timed out before the request was sent.",
                is_definite_rejection=True,
            )
        except httpx.ConnectError:
            # Network-level connect failure: definite rejection.
            raise LLMProviderError(
                "Failed to establish a connection to Groq.",
                is_definite_rejection=True,
            )
        except httpx.ReadTimeout:
            # Read timeout AFTER connecting: provider may have started processing.
            raise LLMTimeoutError(
                "Groq read timeout: the provider may have started processing the request."
            )
        except httpx.WriteTimeout:
            # Write timeout: request body may have been partially received.
            raise LLMTimeoutError(
                "Groq write timeout: unable to confirm whether the request was received."
            )
        except httpx.PoolTimeout:
            # Connection pool timeout: uncertain dispatch status.
            raise LLMTimeoutError(
                "Groq connection pool timeout: dispatch status uncertain."
            )
        except httpx.TimeoutException as exc:
            # Catch-all for other httpx timeout variants — treat as ambiguous.
            raise LLMTimeoutError(
                f"Groq request timed out ({type(exc).__name__})."
            ) from None
        except httpx.HTTPError as exc:
            # Remaining transport/protocol/decoding errors (e.g. RemoteProtocolError,
            # ReadError, WriteError, CloseError, DecodingError) — sanitize and treat as ambiguous.
            raise LLMProviderError(
                f"Groq transport error ({type(exc).__name__}); outcome is ambiguous.",
                is_definite_rejection=False,
            ) from None

        end_time = time.monotonic()
        latency_ms = int((end_time - start_time) * 1000)

        # -----------------------------------------------------------------
        # HTTP error classification
        # -----------------------------------------------------------------
        status_code = response.status_code

        if status_code in _DEFINITE_REJECTION_STATUS_CODES:
            raise LLMProviderError(
                f"Groq returned HTTP {status_code}: request definitively rejected.",
                status_code=status_code,
                is_definite_rejection=True,
            )

        if status_code in _AMBIGUOUS_RATE_LIMIT_STATUS_CODES:
            # 429: treat as ambiguous — do NOT release reservation.
            raise LLMProviderError(
                f"Groq returned HTTP {status_code}: rate limit or quota exceeded; "
                "outcome is ambiguous.",
                status_code=status_code,
                is_definite_rejection=False,
            )

        if status_code >= 500:
            # 5xx: provider-side failure; dispatch status is uncertain.
            raise LLMProviderError(
                f"Groq returned HTTP {status_code}: upstream server error; outcome is ambiguous.",
                status_code=status_code,
                is_definite_rejection=False,
            )

        if status_code != 200:
            # Any other unexpected status code — treat as ambiguous.
            raise LLMProviderError(
                f"Groq returned unexpected HTTP {status_code}.",
                status_code=status_code,
                is_definite_rejection=False,
            )

        # -----------------------------------------------------------------
        # Parse JSON response body
        # -----------------------------------------------------------------
        try:
            response_json: dict[str, Any] = response.json()
        except Exception:
            # Malformed JSON on HTTP 200 — ambiguous (generation may have occurred).
            raise LLMProviderError(
                "Groq returned HTTP 200 but response body is not valid JSON; outcome is ambiguous.",
                status_code=200,
                is_definite_rejection=False,
            )

        return self._parse_response(response_json, latency_ms)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _build_request_body(
        self,
        messages: list[LLMMessage],
        system_prompt: str | None,
        temperature: float,
        max_tokens: int,
    ) -> dict[str, Any]:
        """Construct the JSON payload for the Groq Chat Completions endpoint."""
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
    ) -> LLMResponse:
        """Parse and validate a Groq Chat Completions HTTP 200 response.

        Raises:
            LLMProviderError: If the response structure or usage values are
                invalid or inconsistent.  Classified as ambiguous (generation
                may have already occurred).
        """
        # 1. Extract choices
        choices = response_json.get("choices")
        if not choices or not isinstance(choices, list) or len(choices) == 0:
            raise LLMProviderError(
                "Groq response missing 'choices'; outcome is ambiguous.",
                status_code=200,
                is_definite_rejection=False,
            )

        first_choice = choices[0]
        if not isinstance(first_choice, dict):
            raise LLMProviderError(
                "Groq response 'choices[0]' is not an object; outcome is ambiguous.",
                status_code=200,
                is_definite_rejection=False,
            )

        # 2. Extract message content (never substitute 'reasoning' metadata for user-visible content)
        message = first_choice.get("message")
        if not isinstance(message, dict):
            raise LLMProviderError(
                "Groq response 'choices[0].message' is missing or not an object; "
                "outcome is ambiguous.",
                status_code=200,
                is_definite_rejection=False,
            )

        content = message.get("content")
        if not isinstance(content, str):
            raise LLMProviderError(
                "Groq response 'choices[0].message.content' is missing or not a string; "
                "outcome is ambiguous.",
                status_code=200,
                is_definite_rejection=False,
            )

        finish_reason = first_choice.get("finish_reason") or "stop"
        if not isinstance(finish_reason, str):
            finish_reason = "stop"

        # 3. Extract optional request ID (safe to omit if absent)
        request_id: str | None = None
        raw_id = response_json.get("id")
        if isinstance(raw_id, str) and raw_id.strip():
            request_id = raw_id.strip()

        # 4. Extract and validate usage
        raw_usage = response_json.get("usage")
        if not isinstance(raw_usage, dict):
            raise LLMProviderError(
                "Groq response missing 'usage'; cannot safely account for token costs; "
                "outcome is ambiguous.",
                status_code=200,
                is_definite_rejection=False,
            )

        prompt_tokens = raw_usage.get("prompt_tokens")
        completion_tokens = raw_usage.get("completion_tokens")
        total_tokens = raw_usage.get("total_tokens")

        # Validate types and non-negativity
        for field_name, value in [
            ("prompt_tokens", prompt_tokens),
            ("completion_tokens", completion_tokens),
            ("total_tokens", total_tokens),
        ]:
            if isinstance(value, bool) or not isinstance(value, int):
                raise LLMProviderError(
                    f"Groq usage.{field_name} is not an integer ({type(value).__name__}); "
                    "outcome is ambiguous.",
                    status_code=200,
                    is_definite_rejection=False,
                )
            if value < 0:
                raise LLMProviderError(
                    f"Groq usage.{field_name} is negative ({value}); "
                    "outcome is ambiguous.",
                    status_code=200,
                    is_definite_rejection=False,
                )

        # Extract and validate optional cached prompt tokens.
        # Groq reports cached_tokens as a subset of prompt_tokens (0 <= cached <= prompt_tokens).
        cached_tokens = 0
        prompt_details = raw_usage.get("prompt_tokens_details")
        if prompt_details is not None:
            if not isinstance(prompt_details, dict):
                raise LLMProviderError(
                    "Groq usage.prompt_tokens_details is not an object; "
                    "outcome is ambiguous.",
                    status_code=200,
                    is_definite_rejection=False,
                )
            raw_cached = prompt_details.get("cached_tokens")
            if raw_cached is not None:
                if isinstance(raw_cached, bool) or not isinstance(raw_cached, int):
                    raise LLMProviderError(
                        f"Groq usage.prompt_tokens_details.cached_tokens is not an integer "
                        f"({type(raw_cached).__name__}); outcome is ambiguous.",
                        status_code=200,
                        is_definite_rejection=False,
                    )
                if raw_cached < 0:
                    raise LLMProviderError(
                        f"Groq usage.prompt_tokens_details.cached_tokens is negative ({raw_cached}); "
                        "outcome is ambiguous.",
                        status_code=200,
                        is_definite_rejection=False,
                    )
                if raw_cached > prompt_tokens:
                    raise LLMProviderError(
                        f"Groq usage.prompt_tokens_details.cached_tokens ({raw_cached}) exceeds "
                        f"prompt_tokens ({prompt_tokens}); outcome is ambiguous.",
                        status_code=200,
                        is_definite_rejection=False,
                    )
                cached_tokens = raw_cached

        # Warn on total_tokens inconsistency but use the actual reported values.
        # Do not raise — the content was successfully generated.
        expected_total = prompt_tokens + completion_tokens
        if total_tokens != expected_total:
            logger.warning(
                "Groq usage total_tokens=%d does not equal prompt_tokens=%d + "
                "completion_tokens=%d (expected %d); using reported values.",
                total_tokens,
                prompt_tokens,
                completion_tokens,
                expected_total,
            )

        return LLMResponse(
            content=content,
            model=self.model_name,
            usage=LLMUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                cached_prompt_tokens=cached_tokens,
            ),
            finish_reason=finish_reason,
            latency_ms=latency_ms,
            request_id=request_id,
        )
