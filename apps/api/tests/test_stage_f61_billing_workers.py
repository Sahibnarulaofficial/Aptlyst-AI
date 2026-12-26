"""Offline unit tests for Stage F.6.1 bounded billing lifecycle workers."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest

from app.config import settings
from app.workers.billing_lifecycle_workers import (
    BillingWorkerConfigError,
    run_billing_event_queue_worker_once,
    run_free_trial_expiry_worker_once,
    run_purchased_credit_expiry_worker_once,
    run_subscription_expiry_worker_once,
)


def test_all_four_billing_worker_flags_default_false() -> None:
    assert settings.billing_event_queue_worker_enabled is False
    assert settings.free_trial_expiry_worker_enabled is False
    assert settings.purchased_credit_expiry_worker_enabled is False
    assert settings.subscription_expiry_worker_enabled is False


@pytest.mark.asyncio
async def test_disabled_workers_perform_zero_db_calls() -> None:
    db = MagicMock()
    db.execute = AsyncMock()
    r1 = await run_billing_event_queue_worker_once(db, event_resolver=MagicMock(), credit_client=MagicMock())
    r2 = await run_free_trial_expiry_worker_once(db)
    r3 = await run_purchased_credit_expiry_worker_once(db, actor_user_id=uuid.uuid4(), credit_client=MagicMock())
    r4 = await run_subscription_expiry_worker_once(db)
    for r in (r1, r2, r3, r4):
        assert r.disabled is True
        assert r.stop_reason == "disabled"
        assert r.items_scanned == 0
    assert db.execute.await_count == 0


@pytest.mark.asyncio
async def test_enabled_workers_fail_closed_without_credit_client(monkeypatch) -> None:
    monkeypatch.setattr(settings, "billing_event_queue_worker_enabled", True)
    monkeypatch.setattr(settings, "purchased_credit_expiry_worker_enabled", True)
    db = MagicMock()
    with pytest.raises(BillingWorkerConfigError):
        await run_billing_event_queue_worker_once(db, event_resolver=MagicMock(), credit_client=None)
    with pytest.raises(BillingWorkerConfigError):
        await run_purchased_credit_expiry_worker_once(db, actor_user_id=uuid.uuid4(), credit_client=None)


@pytest.mark.asyncio
async def test_free_trial_worker_respects_stop_event_and_isolates_failures(monkeypatch) -> None:
    monkeypatch.setattr(settings, "free_trial_expiry_worker_enabled", True)
    db = MagicMock()
    stop = asyncio.Event()
    stop.set()
    r_stop = await run_free_trial_expiry_worker_once(db, stop_event=stop)
    assert r_stop.stop_reason == "shutdown"

    fake_expired = MagicMock(status="expired")
    fake_paid = MagicMock(status="paid_subscription_active")
    with patch(
        "app.workers.billing_lifecycle_workers.sweep_expired_free_trials",
        new=AsyncMock(return_value=[fake_expired, fake_paid, RuntimeError("boom")]),
    ):
        r = await run_free_trial_expiry_worker_once(db, batch_limit=10)
    assert (r.items_scanned, r.items_processed, r.items_skipped, r.items_failed, r.stop_reason) == (
        3, 1, 1, 1, "idle"
    )
