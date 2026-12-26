"""Shared async HTTP transport, error classification, and metadata helpers for BYOK adapters.

Design invariants:
- Async `httpx` only, with explicit connect/read/write/pool timeouts.
- Zero automatic retries (ambiguous upstream requests must never be retried blindly).
- Zero global mutable credential state.
- `asyncio.CancelledError` is always propagated untouched.
- Exception chains are severed (`from None`) so secret-bearing httpx Request objects
  and headers cannot leak through tracebacks, structured logs, or API errors.
- Classification is conservative: only provable pre-dispatch connect failures and
  explicitly configured rejection status codes set `is_definite_rejection=True`.
"""

from __future__ import annotations

import enum
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

import httpx

from app.services.llm.base import LLMProviderError, LLMTimeoutError

DEFAULT_DEFINITE_REJECTION_STATUSES: frozenset[int] = frozenset(
    {400, 401, 403, 404, 413, 422}
)
_MAX_REQUEST_ID_LENGTH = 128


class ProviderErrorCategory(str, enum.Enum):
    """Bounded internal category for sanitized upstream provider errors."""

    AUTHENTICATION_REJECTED = "authentication_rejected"
    INVALID_REQUEST = "invalid_request"
    CONNECT_FAILURE = "connect_failure"
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    SERVER_ERROR = "server_error"
    MALFORMED_RESPONSE = "malformed_response"
    TRANSPORT_ERROR = "transport_error"
    UNEXPECTED_STATUS = "unexpected_status"


class ClassifiedProviderError(LLMProviderError):
    """`LLMProviderError` carrying bounded diagnostic metadata (never secrets)."""

    def __init__(
        self,
        message: str,
        *,
        category: ProviderErrorCategory,
        status_code: int | None = None,
        is_definite_rejection: bool = False,
        request_id: str | None = None,
        latency_ms: int = 0,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            is_definite_rejection=is_definite_rejection,
        )
        self.category = category
        self.request_id = request_id
        self.latency_ms = latency_ms

    def to_diagnostic_dict(self) -> dict[str, Any]:
        """Return safe, secret-free diagnostic metadata suitable for structured logs."""
        return {
            "category": self.category.value,
            "status_code": self.status_code,
            "is_definite_rejection": self.is_definite_rejection,
            "request_id": self.request_id,
            "latency_ms": self.latency_ms,
        }


@dataclass(frozen=True)
class ProviderHttpMetadata:
    """Safe, bounded metadata extracted from an upstream provider HTTP call."""

    status_code: int | None
    request_id: str | None
    latency_ms: int
    error_category: ProviderErrorCategory | None = None
    is_definite_rejection: bool | None = None


@dataclass(frozen=True)
class ProviderHttpTimeout:
    """Explicit timeout configuration for every phase of an async provider request."""

    connect: float = 5.0
    read: float = 10.0
    write: float = 10.0
    pool: float = 5.0

    def to_httpx_timeout(self) -> httpx.Timeout:
        return httpx.Timeout(
            connect=self.connect,
            read=self.read,
            write=self.write,
            pool=self.pool,
        )


def extract_request_id(
    headers: Mapping[str, str] | httpx.Headers | None,
    candidate_headers: Sequence[str],
) -> str | None:
    """Extract a sanitized provider request ID from approved header names only.

    Returns `None` if absent, empty, oversized, or containing control characters.
    Never invents synthetic request IDs.
    """
    if headers is None or not candidate_headers:
        return None

    lowered = {str(k).lower(): str(v) for k, v in headers.items()}
    for name in candidate_headers:
        raw = lowered.get(name.strip().lower())
        if not raw:
            continue
        cleaned = raw.strip()
        if not cleaned or len(cleaned) > _MAX_REQUEST_ID_LENGTH:
            continue
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
            continue
        return cleaned
    return None


def classify_http_error(
    provider_name: str,
    status_code: int,
    *,
    request_id: str | None = None,
    latency_ms: int = 0,
    definite_rejection_statuses: frozenset[int] = DEFAULT_DEFINITE_REJECTION_STATUSES,
    rate_limit_is_definite: bool = False,
) -> ClassifiedProviderError:
    """Classify an upstream non-200 HTTP status into a sanitized `ClassifiedProviderError`."""
    safe_provider = (provider_name or "provider").strip().lower()

    if status_code in (401, 403):
        is_def = status_code in definite_rejection_statuses
        return ClassifiedProviderError(
            f"{safe_provider} rejected authentication (HTTP {status_code}).",
            category=ProviderErrorCategory.AUTHENTICATION_REJECTED,
            status_code=status_code,
            is_definite_rejection=is_def,
            request_id=request_id,
            latency_ms=latency_ms,
        )

    if status_code in definite_rejection_statuses:
        return ClassifiedProviderError(
            f"{safe_provider} returned HTTP {status_code}: request definitively rejected.",
            category=ProviderErrorCategory.INVALID_REQUEST,
            status_code=status_code,
            is_definite_rejection=True,
            request_id=request_id,
            latency_ms=latency_ms,
        )

    if status_code == 429:
        qualifier = "definitely rejected" if rate_limit_is_definite else "outcome is ambiguous"
        return ClassifiedProviderError(
            f"{safe_provider} returned HTTP 429: rate limit exceeded; {qualifier}.",
            category=ProviderErrorCategory.RATE_LIMITED,
            status_code=status_code,
            is_definite_rejection=rate_limit_is_definite,
            request_id=request_id,
            latency_ms=latency_ms,
        )

    if status_code >= 500:
        return ClassifiedProviderError(
            f"{safe_provider} returned HTTP {status_code}: upstream server error; outcome is ambiguous.",
            category=ProviderErrorCategory.SERVER_ERROR,
            status_code=status_code,
            is_definite_rejection=False,
            request_id=request_id,
            latency_ms=latency_ms,
        )

    return ClassifiedProviderError(
        f"{safe_provider} returned unexpected HTTP {status_code}; outcome is ambiguous.",
        category=ProviderErrorCategory.UNEXPECTED_STATUS,
        status_code=status_code,
        is_definite_rejection=False,
        request_id=request_id,
        latency_ms=latency_ms,
    )


async def post_json_with_sanitized_errors(
    *,
    provider_name: str,
    url: str,
    headers: Mapping[str, str],
    json_body: dict[str, Any],
    timeout: ProviderHttpTimeout | None = None,
    request_id_headers: Sequence[str] = (),
    definite_rejection_statuses: frozenset[int] = DEFAULT_DEFINITE_REJECTION_STATUSES,
    rate_limit_is_definite: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[dict[str, Any], ProviderHttpMetadata]:
    """Execute a single async JSON POST without retries and return `(payload, metadata)`.

    Never logs headers, request bodies, or raw upstream response bodies.
    Never retains httpx exception chains (`from None`) so credentials cannot leak.
    """
    safe_provider = (provider_name or "provider").strip().lower()
    effective_timeout = timeout or ProviderHttpTimeout()
    start_time = time.monotonic()

    try:
        async with httpx.AsyncClient(
            transport=transport,
            timeout=effective_timeout.to_httpx_timeout(),
        ) as client:
            response = await client.post(
                url,
                headers=dict(headers),
                json=json_body,
            )
    except httpx.ConnectTimeout:
        latency_ms = int((time.monotonic() - start_time) * 1000)
        raise ClassifiedProviderError(
            f"Connection to {safe_provider} timed out before dispatch.",
            category=ProviderErrorCategory.CONNECT_FAILURE,
            is_definite_rejection=True,
            latency_ms=latency_ms,
        ) from None
    except httpx.ConnectError:
        latency_ms = int((time.monotonic() - start_time) * 1000)
        raise ClassifiedProviderError(
            f"Failed to establish a connection to {safe_provider}.",
            category=ProviderErrorCategory.CONNECT_FAILURE,
            is_definite_rejection=True,
            latency_ms=latency_ms,
        ) from None
    except httpx.ReadTimeout:
        raise LLMTimeoutError(
            f"{safe_provider} read timeout: the provider may have started processing the request."
        ) from None
    except httpx.WriteTimeout:
        raise LLMTimeoutError(
            f"{safe_provider} write timeout: unable to confirm whether the request was received."
        ) from None
    except httpx.PoolTimeout:
        raise LLMTimeoutError(
            f"{safe_provider} connection pool timeout: dispatch status uncertain."
        ) from None
    except httpx.TimeoutException as exc:
        raise LLMTimeoutError(
            f"{safe_provider} request timed out ({type(exc).__name__})."
        ) from None
    except httpx.HTTPError as exc:
        latency_ms = int((time.monotonic() - start_time) * 1000)
        raise ClassifiedProviderError(
            f"{safe_provider} transport error ({type(exc).__name__}); outcome is ambiguous.",
            category=ProviderErrorCategory.TRANSPORT_ERROR,
            is_definite_rejection=False,
            latency_ms=latency_ms,
        ) from None

    latency_ms = int((time.monotonic() - start_time) * 1000)
    request_id = extract_request_id(response.headers, request_id_headers)
    status_code = response.status_code

    if status_code != 200:
        raise classify_http_error(
            safe_provider,
            status_code,
            request_id=request_id,
            latency_ms=latency_ms,
            definite_rejection_statuses=definite_rejection_statuses,
            rate_limit_is_definite=rate_limit_is_definite,
        )

    try:
        payload = response.json()
    except Exception:
        raise ClassifiedProviderError(
            f"{safe_provider} returned HTTP 200 with invalid JSON; outcome is ambiguous.",
            category=ProviderErrorCategory.MALFORMED_RESPONSE,
            status_code=200,
            is_definite_rejection=False,
            request_id=request_id,
            latency_ms=latency_ms,
        ) from None

    if not isinstance(payload, dict):
        raise ClassifiedProviderError(
            f"{safe_provider} returned HTTP 200 with non-object JSON payload; outcome is ambiguous.",
            category=ProviderErrorCategory.MALFORMED_RESPONSE,
            status_code=200,
            is_definite_rejection=False,
            request_id=request_id,
            latency_ms=latency_ms,
        )

    return payload, ProviderHttpMetadata(
        status_code=status_code,
        request_id=request_id,
        latency_ms=latency_ms,
    )


async def iter_sse_events(lines: AsyncIterator[str]) -> AsyncIterator[tuple[str | None, str]]:
    """Parse Server-Sent Events lines into ``(event_name, data)`` tuples.

    Ignores comment lines (starting with ``:``) and dispatches on blank lines.
    Flushes any buffered ``data:`` payload if the stream ends without a trailing blank line.
    """
    event_name: str | None = None
    data_lines: list[str] = []

    async for raw_line in lines:
        line = raw_line.rstrip("\r")
        if line == "":
            if data_lines:
                yield event_name, "\n".join(data_lines)
                event_name = None
                data_lines = []
            else:
                event_name = None
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_name = line[6:].strip() or None
            continue
        if line.startswith("data:"):
            value = line[5:]
            if value.startswith(" "):
                value = value[1:]
            data_lines.append(value)

    if data_lines:
        yield event_name, "\n".join(data_lines)


async def stream_sse_post(
    *,
    provider_name: str,
    url: str,
    headers: Mapping[str, str],
    json_body: dict[str, Any],
    timeout: ProviderHttpTimeout | None = None,
    request_id_headers: Sequence[str] = (),
    definite_rejection_statuses: frozenset[int] = DEFAULT_DEFINITE_REJECTION_STATUSES,
    rate_limit_is_definite: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
) -> AsyncIterator[tuple[str | None, str, ProviderHttpMetadata]]:
    """Execute a single async streaming JSON POST and yield SSE ``(event, data, meta)`` tuples.

    - Guarantees the HTTP response stream and client close on completion, error,
      early consumer exit, or ``asyncio.CancelledError``.
    - Never logs headers, request bodies, or raw upstream response bodies.
    - Severs httpx exception chains (``from None``) so credentials cannot leak.
    - Zero automatic retries.
    """
    safe_provider = (provider_name or "provider").strip().lower()
    effective_timeout = timeout or ProviderHttpTimeout()
    start_time = time.monotonic()

    try:
        async with httpx.AsyncClient(
            transport=transport,
            timeout=effective_timeout.to_httpx_timeout(),
        ) as client:
            async with client.stream(
                "POST",
                url,
                headers=dict(headers),
                json=json_body,
            ) as response:
                latency_ms = int((time.monotonic() - start_time) * 1000)
                request_id = extract_request_id(response.headers, request_id_headers)
                status_code = response.status_code

                if status_code != 200:
                    raise classify_http_error(
                        safe_provider,
                        status_code,
                        request_id=request_id,
                        latency_ms=latency_ms,
                        definite_rejection_statuses=definite_rejection_statuses,
                        rate_limit_is_definite=rate_limit_is_definite,
                    )

                async for event_name, data in iter_sse_events(response.aiter_lines()):
                    yield event_name, data, ProviderHttpMetadata(
                        status_code=200,
                        request_id=request_id,
                        latency_ms=int((time.monotonic() - start_time) * 1000),
                    )
    except ClassifiedProviderError:
        raise
    except LLMTimeoutError:
        raise
    except httpx.ConnectTimeout:
        latency_ms = int((time.monotonic() - start_time) * 1000)
        raise ClassifiedProviderError(
            f"Connection to {safe_provider} timed out before dispatch.",
            category=ProviderErrorCategory.CONNECT_FAILURE,
            is_definite_rejection=True,
            latency_ms=latency_ms,
        ) from None
    except httpx.ConnectError:
        latency_ms = int((time.monotonic() - start_time) * 1000)
        raise ClassifiedProviderError(
            f"Failed to establish a connection to {safe_provider}.",
            category=ProviderErrorCategory.CONNECT_FAILURE,
            is_definite_rejection=True,
            latency_ms=latency_ms,
        ) from None
    except httpx.ReadTimeout:
        raise LLMTimeoutError(
            f"{safe_provider} read timeout: the provider may have started processing the request."
        ) from None
    except httpx.WriteTimeout:
        raise LLMTimeoutError(
            f"{safe_provider} write timeout: unable to confirm whether the request was received."
        ) from None
    except httpx.PoolTimeout:
        raise LLMTimeoutError(
            f"{safe_provider} connection pool timeout: dispatch status uncertain."
        ) from None
    except httpx.TimeoutException as exc:
        raise LLMTimeoutError(
            f"{safe_provider} request timed out ({type(exc).__name__})."
        ) from None
    except httpx.HTTPError as exc:
        latency_ms = int((time.monotonic() - start_time) * 1000)
        raise ClassifiedProviderError(
            f"{safe_provider} transport error ({type(exc).__name__}); outcome is ambiguous.",
            category=ProviderErrorCategory.TRANSPORT_ERROR,
            is_definite_rejection=False,
            latency_ms=latency_ms,
        ) from None
