"""Deterministic mock LLM provider for development and automated testing.

Identified strictly as a development and test implementation. Must never silently
run in production environments.
"""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from app.config import settings
from app.services.llm.base import (
    BaseLLMProvider,
    LLMConfigurationError,
    LLMMessage,
    LLMProviderError,
    LLMResponse,
    LLMStreamEvent,
    LLMTimeoutError,
    LLMUsage,
)


class MockLLMProvider(BaseLLMProvider):
    """Deterministic, configurable mock LLM provider for testing and local dev.

    Guarantees:
    - Zero external network requests.
    - Zero API keys required.
    - Deterministic replies for reproducible integration tests.
    - Strict rejection if instantiated in production unless explicitly allowed.
    """

    provider_name: str = "mock"

    def __init__(
        self,
        model_name: str = "mock-gpt-4o-mini",
        canned_response: str | None = None,
        force_timeout: bool = False,
        force_error: str | None = None,
        force_error_is_definite: bool = True,
        simulated_delay: float = 0.0,
        stream_chunk_size: int = 16,
        force_stream_error_after_chunks: int | None = None,
        allow_in_production: bool = False,
    ):
        is_prod = settings.environment.strip().lower() in ("production", "prod")
        if is_prod and not allow_in_production and not settings.llm_allow_mock_in_production:
            raise LLMConfigurationError(
                "MockLLMProvider is strictly for development and automated testing. "
                "It is prohibited from running in production environments."
            )

        self.model_name = model_name
        self.canned_response = canned_response
        self.force_timeout = force_timeout
        self.force_error = force_error
        self.force_error_is_definite = force_error_is_definite
        self.simulated_delay = simulated_delay
        self.stream_chunk_size = max(1, stream_chunk_size)
        self.force_stream_error_after_chunks = force_stream_error_after_chunks
        self.call_count = 0
        self.last_prompt_messages: list[LLMMessage] = []
        self.last_system_prompt: str | None = None

    async def generate_reply(
        self,
        messages: list[LLMMessage],
        system_prompt: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 1000,
        timeout_seconds: float = 10.0,
    ) -> LLMResponse:
        self.call_count += 1
        self.last_prompt_messages = list(messages)
        self.last_system_prompt = system_prompt

        # 1. Simulated delay
        if self.simulated_delay > 0:
            if self.simulated_delay >= timeout_seconds or self.force_timeout:
                await asyncio.sleep(min(self.simulated_delay, 0.05))  # Keep tests fast
                raise LLMTimeoutError(
                    f"Mock generation exceeded timeout of {timeout_seconds}s"
                )
            await asyncio.sleep(self.simulated_delay)

        # 2. Simulated explicit timeout
        if self.force_timeout:
            raise LLMTimeoutError(
                f"Mock generation forcibly timed out after {timeout_seconds}s"
            )

        # 3. Simulated upstream provider error
        if self.force_error:
            raise LLMProviderError(
                f"Mock upstream failure: {self.force_error}",
                is_definite_rejection=self.force_error_is_definite,
            )

        # 4. Extract latest user query for context
        user_queries = [m.content for m in messages if m.role == "user"]
        last_user_query = user_queries[-1] if user_queries else "Hello"

        # 5. Build response content
        if self.canned_response:
            content = self.canned_response
        else:
            truncated_query = last_user_query[:80].strip()
            content = f"[MOCK AI] I received your inquiry: \"{truncated_query}\". How can I assist you further?"

        # 6. Bound output to max_tokens approximation (approx 4 chars per token)
        max_chars = max_tokens * 4
        if len(content) > max_chars:
            content = content[:max_chars].rstrip() + "…"

        # 7. Token accounting approximation
        prompt_chars = sum(len(m.content) for m in messages) + len(system_prompt or "")
        prompt_tokens = max(1, prompt_chars // 4)
        completion_tokens = max(1, len(content) // 4)

        return LLMResponse(
            content=content,
            model=self.model_name,
            usage=LLMUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens,
            ),
            finish_reason="stop",
        )

    async def stream_reply(
        self,
        messages: list[LLMMessage],
        system_prompt: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 1000,
        timeout_seconds: float = 10.0,
    ) -> AsyncIterator[LLMStreamEvent]:
        response = await self.generate_reply(
            messages=messages,
            system_prompt=system_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_seconds=timeout_seconds,
        )
        content = response.content
        chunk_size = self.stream_chunk_size
        chunks = [content[i : i + chunk_size] for i in range(0, len(content), chunk_size)]

        for idx, piece in enumerate(chunks):
            if (
                self.force_stream_error_after_chunks is not None
                and idx >= self.force_stream_error_after_chunks
            ):
                raise LLMProviderError(
                    "Mock mid-stream failure",
                    is_definite_rejection=False,
                )
            yield LLMStreamEvent(
                type="text_delta",
                text=piece,
                model=response.model,
            )

        yield LLMStreamEvent(
            type="done",
            model=response.model,
            usage=response.usage,
            finish_reason=response.finish_reason,
        )
