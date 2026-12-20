"""Stage 3B.3-D-B tests: shared async HTTP transport, error classification, and validator registry."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.services.llm.base import LLMProviderError, LLMTimeoutError
from app.services.llm.byok_validator import (
    BYOKKeyValidator,
    BYOKValidationResult,
    BYOKValidationStatus,
    BYOKValidatorRegistry,
    SUPPORTED_BYOK_VALIDATOR_PROVIDERS,
    UnconfiguredBYOKKeyValidator,
)
from app.services.llm.http_transport import (
    ClassifiedProviderError,
    ProviderErrorCategory,
    ProviderHttpTimeout,
    classify_http_error,
    extract_request_id,
    post_json_with_sanitized_errors,
)

SENTINEL = "sk-SENTINEL-D-B-SECRET-445566"


@pytest.mark.asyncio
async def test_post_json_success_and_request_id_extraction() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        return httpx.Response(
            200,
            headers={"X-Request-Id": "req_abc_123"},
            json={"ok": True, "id": "resp_1"},
        )

    payload, meta = await post_json_with_sanitized_errors(
        provider_name="openai",
        url="https://example.invalid/v1/test",
        headers={"Authorization": f"Bearer {SENTINEL}"},
        json_body={"prompt": "hi"},
        request_id_headers=("x-request-id", "request-id"),
        transport=httpx.MockTransport(handler),
    )
    assert payload == {"ok": True, "id": "resp_1"}
    assert meta.status_code == 200
    assert meta.request_id == "req_abc_123"
    assert meta.latency_ms >= 0


def test_extract_request_id_sanitizes_values() -> None:
    assert extract_request_id({"x-request-id": "  req_123  "}, ("x-request-id",)) == "req_123"
    assert extract_request_id({"request-id": "bad\nvalue"}, ("request-id",)) is None
    assert extract_request_id({"x-request-id": "x" * 200}, ("x-request-id",)) is None
    assert extract_request_id({"other": "abc"}, ("x-request-id",)) is None
    assert extract_request_id(None, ("x-request-id",)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_factory", "expected_cls", "expected_definite"),
    [
        (lambda req: httpx.ConnectTimeout(f"timeout {SENTINEL}", request=req), ClassifiedProviderError, True),
        (lambda req: httpx.ConnectError(f"conn {SENTINEL}", request=req), ClassifiedProviderError, True),
        (lambda req: httpx.ReadTimeout(f"read {SENTINEL}", request=req), LLMTimeoutError, None),
        (lambda req: httpx.WriteTimeout(f"write {SENTINEL}", request=req), LLMTimeoutError, None),
        (lambda req: httpx.PoolTimeout(f"pool {SENTINEL}", request=req), LLMTimeoutError, None),
        (lambda req: httpx.RemoteProtocolError(f"proto {SENTINEL}", request=req), ClassifiedProviderError, False),
    ],
)
async def test_transport_exceptions_classified_and_sanitized(
    exc_factory,
    expected_cls: type[Exception],
    expected_definite: bool | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise exc_factory(request)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(expected_cls) as exc_info:
            await post_json_with_sanitized_errors(
                provider_name="openai",
                url="https://example.invalid/v1/test",
                headers={"Authorization": f"Bearer {SENTINEL}"},
                json_body={"msg": SENTINEL},
                timeout=ProviderHttpTimeout(connect=1.0, read=1.0, write=1.0, pool=1.0),
                transport=httpx.MockTransport(handler),
            )

    # Zero automatic retries
    assert attempts == 1
    # Exception chain severed — secret-bearing httpx Request not retained
    assert exc_info.value.__cause__ is None
    assert SENTINEL not in str(exc_info.value)
    assert SENTINEL not in caplog.text
    if expected_definite is not None:
        assert isinstance(exc_info.value, LLMProviderError)
        assert exc_info.value.is_definite_rejection is expected_definite
        if isinstance(exc_info.value, ClassifiedProviderError):
            diag = exc_info.value.to_diagnostic_dict()
            assert SENTINEL not in json.dumps(diag)


@pytest.mark.asyncio
async def test_cancellation_propagates_untouched() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await post_json_with_sanitized_errors(
            provider_name="claude",
            url="https://example.invalid/v1/messages",
            headers={"x-api-key": SENTINEL},
            json_body={},
            transport=httpx.MockTransport(handler),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "expected_cat", "expected_definite"),
    [
        (401, ProviderErrorCategory.AUTHENTICATION_REJECTED, True),
        (403, ProviderErrorCategory.AUTHENTICATION_REJECTED, True),
        (400, ProviderErrorCategory.INVALID_REQUEST, True),
        (404, ProviderErrorCategory.INVALID_REQUEST, True),
        (429, ProviderErrorCategory.RATE_LIMITED, False),
        (500, ProviderErrorCategory.SERVER_ERROR, False),
        (503, ProviderErrorCategory.SERVER_ERROR, False),
        (418, ProviderErrorCategory.UNEXPECTED_STATUS, False),
    ],
)
async def test_http_status_classification_and_body_redaction(
    status_code: int,
    expected_cat: ProviderErrorCategory,
    expected_definite: bool,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            headers={"request-id": "req_err_9"},
            text=f'{{"error": "leaked {SENTINEL}"}}',
        )

    with pytest.raises(ClassifiedProviderError) as exc_info:
        await post_json_with_sanitized_errors(
            provider_name="gemini",
            url="https://example.invalid/v1beta/test",
            headers={"x-goog-api-key": SENTINEL},
            json_body={},
            request_id_headers=("request-id",),
            transport=httpx.MockTransport(handler),
        )

    err = exc_info.value
    assert err.category == expected_cat
    assert err.status_code == status_code
    assert err.is_definite_rejection is expected_definite
    assert err.request_id == "req_err_9"
    assert SENTINEL not in str(err)
    assert SENTINEL not in json.dumps(err.to_diagnostic_dict())


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_body", ["not-json{{{", "[1, 2, 3]"])
async def test_malformed_200_response_is_ambiguous(bad_body: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=bad_body)

    with pytest.raises(ClassifiedProviderError) as exc_info:
        await post_json_with_sanitized_errors(
            provider_name="openai",
            url="https://example.invalid/v1/test",
            headers={"Authorization": f"Bearer {SENTINEL}"},
            json_body={},
            transport=httpx.MockTransport(handler),
        )
    assert exc_info.value.category == ProviderErrorCategory.MALFORMED_RESPONSE
    assert exc_info.value.is_definite_rejection is False
    assert exc_info.value.status_code == 200


@pytest.mark.asyncio
async def test_validator_registry_isolation_fail_closed_and_sanitization() -> None:
    assert SUPPORTED_BYOK_VALIDATOR_PROVIDERS == frozenset({"openai", "gemini", "claude"})
    registry_a = BYOKValidatorRegistry()
    registry_b = BYOKValidatorRegistry()

    # Missing validator fails closed
    for p in ("openai", "gemini", "claude"):
        assert isinstance(registry_a.get(p), UnconfiguredBYOKKeyValidator)
        res = await registry_a.validate_key(provider=p, api_key=SecretStr(SENTINEL))
        assert res.status == BYOKValidationStatus.VALIDATOR_NOT_CONFIGURED

    # Unsupported provider rejected
    with pytest.raises(ValueError, match="Unsupported BYOK validator provider"):
        registry_a.register("groq", UnconfiguredBYOKKeyValidator())
    with pytest.raises(ValueError, match="Unsupported BYOK validator provider"):
        registry_a.get("groq")

    class _ExplodingValidator(BYOKKeyValidator):
        async def validate_key(self, *, provider: str, api_key: SecretStr) -> BYOKValidationResult:
            raise RuntimeError(f"boom {api_key.get_secret_value()}")

    class _OkValidator(BYOKKeyValidator):
        async def validate_key(self, *, provider: str, api_key: SecretStr) -> BYOKValidationResult:
            return BYOKValidationResult(status=BYOKValidationStatus.VALID, message="ok")

    registry_a.register("openai", _OkValidator())
    registry_a.register("claude", _ExplodingValidator())

    # Isolation between registries
    assert isinstance(registry_b.get("openai"), UnconfiguredBYOKKeyValidator)

    ok_res = await registry_a.validate_key(provider="openai", api_key=SecretStr(SENTINEL))
    assert ok_res.is_valid is True

    err_res = await registry_a.validate_key(provider="claude", api_key=SecretStr(SENTINEL))
    assert err_res.status == BYOKValidationStatus.PROVIDER_UNAVAILABLE
    assert SENTINEL not in err_res.message
