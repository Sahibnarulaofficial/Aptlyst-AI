"""Focused runtime-wiring tests for Stage F.5.5.4E BYOK persistence integration."""

from __future__ import annotations

import contextlib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest

from app.services.billing.byok_usage import safe_record_byok_usage
from app.services.llm.base import LLMUsage


@pytest.mark.asyncio
async def test_safe_record_byok_usage_uses_savepoint_and_isolates_db_errors() -> None:
    org_id, bot_id, conv_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    fake_rec = MagicMock()
    db = MagicMock()

    @contextlib.asynccontextmanager
    async def _nested():
        yield

    db.begin_nested = _nested

    # 1. Success path returns (record, None)
    with patch("app.services.billing.byok_usage.record_byok_usage", new=AsyncMock(return_value=fake_rec)) as m:
        rec, err = await safe_record_byok_usage(
            db,
            organization_id=org_id,
            chatbot_id=bot_id,
            conversation_id=conv_id,
            request_correlation_id="reply:123",
            provider="openai",
            model_name="gpt-4o",
            delivery_mode="non_streaming",
            outcome="completed",
            usage=LLMUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )
        assert rec is fake_rec
        assert err is None
        assert m.await_count == 1

    # 2. Failure path catches error inside savepoint and returns (None, exc)
    with patch(
        "app.services.billing.byok_usage.record_byok_usage",
        new=AsyncMock(side_effect=RuntimeError("db write failed")),
    ):
        rec, err = await safe_record_byok_usage(
            db,
            organization_id=org_id,
            chatbot_id=bot_id,
            conversation_id=conv_id,
            request_correlation_id="reply:456",
            provider="claude",
            model_name="claude-3-5-sonnet",
            delivery_mode="streaming",
            outcome="completed",
            usage=None,
        )
        assert rec is None
        assert isinstance(err, RuntimeError)


@pytest.mark.asyncio
async def test_provider_aliases_normalize_to_canonical_byok_providers() -> None:
    org_id, bot_id, conv_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    db = MagicMock()
    not_found = MagicMock()
    not_found.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=not_found)

    # Alias 'anthropic' -> 'claude' and 'google_gemini' -> 'gemini' pass provider validation
    # and proceed directly to tenant ownership check (raising ByokUsageTenantError, not ValidationError).
    from app.services.billing.byok_usage import ByokUsageTenantError, record_byok_usage

    for alias in ("anthropic", "google", "google_gemini"):
        with pytest.raises(ByokUsageTenantError):
            await record_byok_usage(
                db,
                organization_id=org_id,
                chatbot_id=bot_id,
                conversation_id=conv_id,
                request_correlation_id=f"req-{alias}",
                provider=alias,
                model_name="test-model",
                delivery_mode="non_streaming",
                outcome="completed",
            )


def test_both_orchestrators_wire_safe_record_byok_usage_across_all_outcomes() -> None:
    api_dir = Path(__file__).resolve().parent.parent
    non_stream = (api_dir / "app" / "services" / "llm" / "orchestrator.py").read_text(encoding="utf-8")
    streaming = (api_dir / "app" / "services" / "llm" / "streaming_orchestrator.py").read_text(encoding="utf-8")

    # Non-streaming outcomes wired
    for outcome in ("timeout_or_cancelled", "pre_dispatch_failure", "provider_failure", "completed"):
        assert f'outcome="{outcome}"' in non_stream, f"Missing non-streaming BYOK outcome: {outcome}"
    assert "safe_record_byok_usage" in non_stream
    assert 'delivery_mode="non_streaming"' in non_stream

    # Streaming outcomes wired
    for marker in ("pre_dispatch_failure", "timeout_or_cancelled", "partial_stream", "usage_missing_or_malformed", "completed"):
        assert marker in streaming, f"Missing streaming BYOK outcome: {marker}"
    assert "safe_record_byok_usage" in streaming
    assert 'delivery_mode="streaming"' in streaming
