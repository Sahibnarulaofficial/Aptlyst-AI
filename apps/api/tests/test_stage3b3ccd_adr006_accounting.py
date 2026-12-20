"""Stage 3B.3-C-C-D unit tests: strict ADR-006 environment isolation in accounting.reserve_usage."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.config import settings
from app.models.billing import OrganizationBillingPeriod
from app.models.generation import GenerationTask, GenerationTaskStatus
from app.models.subscription import Subscription, SubscriptionStatus
from app.services.billing.accounting import AccountingErrorCode, reserve_usage
from app.services.billing.pricing import MOCK_GPT_4O_MINI_PRICING


class _SqlInspectingAccountingSession:
    """AsyncSession double that records executed SQL predicates and evaluates simple equality."""

    def __init__(
        self,
        *,
        billing_period: OrganizationBillingPeriod,
        subscriptions: list[Subscription],
        task: GenerationTask,
    ) -> None:
        self.billing_period = billing_period
        self.subscriptions = subscriptions
        self.task = task
        self.captured_sql: list[tuple[str, dict[str, Any]]] = []

    def add(self, obj: Any) -> None:
        return None

    async def flush(self) -> None:
        return None

    async def execute(self, stmt: Any):
        compiled = stmt.compile()
        sql = str(compiled)
        params = dict(compiled.params)
        self.captured_sql.append((sql, params))
        res = MagicMock()

        if "organization_billing_periods" in sql:
            res.scalar_one_or_none.return_value = self.billing_period
            return res

        if "generation_tasks" in sql:
            res.scalar_one_or_none.return_value = self.task
            return res

        if "subscriptions" in sql:
            expected_env = params.get("environment_1")
            status_filter = params.get("status_1")
            rows = list(self.subscriptions)
            if expected_env is not None:
                rows = [s for s in rows if s.environment == expected_env]
            if status_filter is not None:
                allowed = set(status_filter) if isinstance(status_filter, (list, tuple, set)) else {status_filter}
                rows = [s for s in rows if s.status in allowed]
            res.scalars.return_value.all.return_value = rows
            res.scalar_one_or_none.return_value = rows[0] if rows else None
            return res

        res.scalar_one_or_none.return_value = None
        res.scalars.return_value.all.return_value = []
        return res


def _make_pro_period(org_id: uuid.UUID, now: datetime) -> OrganizationBillingPeriod:
    return OrganizationBillingPeriod(
        id=uuid.uuid4(),
        organization_id=org_id,
        plan_tier="pro",
        period_start=now - timedelta(days=1),
        period_end=now + timedelta(days=30),
        monthly_token_quota=500_000,
        tokens_used=0,
        tokens_reserved=0,
        cost_micros_used=0,
        cost_micros_reserved=0,
        is_active=True,
        is_blocked=False,
    )


def _make_sub(org_id: uuid.UUID, *, env: str | None, now: datetime, status: SubscriptionStatus = SubscriptionStatus.active) -> Subscription:
    sub = Subscription(
        id=uuid.uuid4(),
        organization_id=org_id,
        provider="razorpay",
        provider_customer_id=f"cust_{org_id.hex[:8]}",
        provider_subscription_id=f"sub_{org_id.hex[:8]}",
        merchant_account_id="test_merchant",
        environment="placeholder",
        plan_tier="pro",
        status=status,
        current_period_start=now - timedelta(days=1),
        current_period_end=now + timedelta(days=30),
    )
    sub.environment = env  # type: ignore[assignment]
    return sub


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runtime_env", "sub_env", "expected_success", "expected_sql_env"),
    [
        # Production requires strictly 'live'
        ("production", "live", True, "live"),
        ("production", "test", False, "live"),
        ("production", None, False, "live"),
        ("production", "", False, "live"),
        ("production", "legacy", False, "live"),
        # Non-production requires strictly 'test'
        ("test", "test", True, "test"),
        ("test", "live", False, "test"),
        ("test", "legacy", False, "test"),
        ("test", "arbitrary_env", False, "test"),
        ("test", None, False, "test"),
        ("test", "   ", False, "test"),
        # Unknown runtime environment fails closed before querying subscriptions
        ("unknown_runtime", "test", False, None),
    ],
)
async def test_reserve_usage_adr006_environment_matrix(
    monkeypatch: pytest.MonkeyPatch,
    runtime_env: str,
    sub_env: str | None,
    expected_success: bool,
    expected_sql_env: str | None,
) -> None:
    monkeypatch.setattr(settings, "environment", runtime_env)
    org_id = uuid.uuid4()
    task_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    bp = _make_pro_period(org_id, now)
    sub = _make_sub(org_id, env=sub_env, now=now)
    task = GenerationTask(
        id=task_id,
        organization_id=org_id,
        billing_period_id=bp.id,
        conversation_id=uuid.uuid4(),
        visitor_message_id=uuid.uuid4(),
        status=GenerationTaskStatus.pending,
        lease_token=uuid.uuid4(),
    )
    session = _SqlInspectingAccountingSession(billing_period=bp, subscriptions=[sub], task=task)

    res = await reserve_usage(
        session,  # type: ignore[arg-type]
        organization_id=org_id,
        task_id=task_id,
        billing_period_id=bp.id,
        pricing=MOCK_GPT_4O_MINI_PRICING,
        now=now,
    )

    assert res.success is expected_success
    sub_queries = [(sql, params) for sql, params in session.captured_sql if "subscriptions" in sql]
    if expected_sql_env is None:
        assert res.error_code == AccountingErrorCode.RECONCILIATION_REQUIRED
        assert sub_queries == []
    else:
        assert len(sub_queries) >= 1
        for sql, params in sub_queries:
            assert "subscriptions.environment =" in sql
            assert "subscriptions.environment !=" not in sql
            assert params.get("environment_1") == expected_sql_env
        if not expected_success:
            assert res.error_code == AccountingErrorCode.SUBSCRIPTION_NOT_FOUND
