"""Offline tests for Stage F.6.2 customer-facing balance & usage read APIs.

Covers:
1. `_format_micro_credits` exact fixed-scale decimal formatting (zero floats).
2. `GET /api/v1/organizations/{org_id}/billing/credits`:
   - unauthenticated -> 401
   - non-member -> 404 (tenant isolation)
   - ledger unconfigured -> explicit `status='unprovisioned', ledger_configured=False`
   - no active billing period -> explicit `status='unprovisioned', ledger_configured=True`
   - no provisioned accounts -> explicit `status='unprovisioned'`
   - included vs purchased pools separated, exact micro-credits & decimals, BYOK excluded
   - optional paginated ledger entries (`include_entries=true`, `pool_type`, `limit`, `offset`)
   - invalid pagination rejected (422)
   - RPC error mapped to safe 503 (zero secret/token leakage)
3. `GET /api/v1/organizations/{org_id}/billing/sessions`:
   - unprovisioned monthly allowance explicitly flagged (never invents quota)
   - included + FIFO prepaid packs separated, exact `usable_now` and `inactive_preserved`
4. `GET /api/v1/organizations/{org_id}/billing/trial`:
   - active 7-day trial (`remaining_seconds > 0`, `ai_available=True`, `trial_inference_provider='groq'`)
   - expired trial (`is_read_only=True`, `ai_available=False`, `remaining_seconds=0`)
   - paid subscription supersedes trial (`status='superseded_by_paid'`)
   - not started (`status='not_started'`)
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

from fastapi import FastAPI, HTTPException, status
from httpx import ASGITransport, AsyncClient
import pytest

from app.api.billing import (
    _format_micro_credits,
    get_credit_ledger_read_client,
    router as billing_router,
)
from app.auth.dependencies import CurrentUser, get_current_user
from app.db.session import get_db
from app.services.billing.credit_ledger.contract import (
    CreditAccountRecord,
    CreditLedgerAuthError,
    CreditLedgerEntryRecord,
)
from app.services.billing.session_packs import OrganizationSessionBalance
from app.services.billing.trial_lifecycle import DashboardAccessDecision


def _build_test_app(
    *,
    user: CurrentUser | None,
    db: AsyncMock,
    ledger_client: object | None = None,
) -> FastAPI:
    app = FastAPI()
    app.include_router(billing_router, prefix="/api/v1")

    async def _override_db():
        yield db

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_credit_ledger_read_client] = lambda: ledger_client
    if user is not None:
        app.dependency_overrides[get_current_user] = lambda: user
    return app


def _scalar_result(value: object) -> MagicMock:
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    res.scalar_one.return_value = value
    scalars = MagicMock()
    scalars.all.return_value = value if isinstance(value, list) else ([] if value is None else [value])
    res.scalars.return_value = scalars
    return res


def test_format_micro_credits_exact_integer_decimal() -> None:
    assert _format_micro_credits(0) == "0.000000"
    assert _format_micro_credits(1) == "0.000001"
    assert _format_micro_credits(123_456) == "0.123456"
    assert _format_micro_credits(1_000_000) == "1.000000"
    assert _format_micro_credits(2_500_000_001) == "2500.000001"
    assert _format_micro_credits(-500) == "-0.000500"


@pytest.mark.asyncio
async def test_credits_requires_auth_and_membership() -> None:
    org_id = uuid.uuid4()
    db = AsyncMock()
    app_unauth = _build_test_app(user=None, db=db)

    async with AsyncClient(transport=ASGITransport(app=app_unauth), base_url="http://test") as client:
        r = await client.get(f"/api/v1/organizations/{org_id}/billing/credits")
    assert r.status_code in (401, 403)

    user = CurrentUser(id=uuid.uuid4(), email="outsider@test.local")
    app_nonmember = _build_test_app(user=user, db=db)
    with patch(
        "app.api.billing._require_org_role",
        side_effect=HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organization not found"),
    ):
        async with AsyncClient(transport=ASGITransport(app=app_nonmember), base_url="http://test") as client:
            r2 = await client.get(f"/api/v1/organizations/{org_id}/billing/credits")
    assert r2.status_code == 404


@pytest.mark.asyncio
async def test_credits_unconfigured_and_unprovisioned_states() -> None:
    org_id = uuid.uuid4()
    bp_id = uuid.uuid4()
    user = CurrentUser(id=uuid.uuid4(), email="member@test.local")
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(id=org_id))
    db.execute = AsyncMock(return_value=_scalar_result(SimpleNamespace(id=bp_id)))

    # Ledger disabled/unconfigured
    app = _build_test_app(user=user, db=db, ledger_client=None)
    with patch("app.api.billing._require_org_role", new=AsyncMock()):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r = await client.get(f"/api/v1/organizations/{org_id}/billing/credits")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "unprovisioned"
    assert body["ledger_configured"] is False
    assert body["provisioned"] is False
    assert body["byok_excluded"] is True
    assert body["included"] is None
    assert body["purchased"] is None
    assert body["total_available_credits"] == "0.000000"

    # Ledger configured, no active billing period
    fake_client = AsyncMock()
    db.execute = AsyncMock(return_value=_scalar_result(None))
    app2 = _build_test_app(user=user, db=db, ledger_client=fake_client)
    with patch("app.api.billing._require_org_role", new=AsyncMock()):
        async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client:
            r2 = await client.get(f"/api/v1/organizations/{org_id}/billing/credits")
    assert r2.status_code == 200
    assert r2.json()["ledger_configured"] is True
    assert r2.json()["provisioned"] is False
    fake_client.list_credit_accounts.assert_not_awaited()

    # Ledger configured, active period, zero accounts
    db.execute = AsyncMock(return_value=_scalar_result(SimpleNamespace(id=bp_id)))
    fake_client.list_credit_accounts = AsyncMock(return_value=[])
    with patch("app.api.billing._require_org_role", new=AsyncMock()):
        async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client:
            r3 = await client.get(f"/api/v1/organizations/{org_id}/billing/credits")
    assert r3.status_code == 200
    assert r3.json()["status"] == "unprovisioned"
    assert r3.json()["provisioned"] is False


@pytest.mark.asyncio
async def test_credits_separates_pools_exact_decimals_and_entries() -> None:
    org_id = uuid.uuid4()
    bp_id = uuid.uuid4()
    inc_id = uuid.uuid4()
    pur_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    user = CurrentUser(id=uuid.uuid4(), email="member@test.local")

    inc_acct = CreditAccountRecord(
        id=inc_id,
        organization_id=org_id,
        billing_period_id=bp_id,
        pool_type="included",
        status="active",
        granted_credits=1_000_000_000,
        consumed_credits=250_123_456,
        reserved_credits=500_000,
        expired_credits=0,
        absorbed_overrun_credits=100,
        created_at=now,
        updated_at=now,
    )
    pur_acct = CreditAccountRecord(
        id=pur_id,
        organization_id=org_id,
        billing_period_id=bp_id,
        pool_type="purchased",
        status="closing",
        granted_credits=200_000_000,
        consumed_credits=10_000_000,
        reserved_credits=1_000_000,
        expired_credits=189_000_000,
        absorbed_overrun_credits=0,
        expired_at=now,
        created_at=now,
        updated_at=now,
    )
    entry = CreditLedgerEntryRecord(
        id=uuid.uuid4(),
        credit_account_id=inc_id,
        organization_id=org_id,
        billing_period_id=bp_id,
        pool_type="included",
        entry_type="consume",
        amount_credits=123_456,
        idempotency_key="consume:1",
        provider="gemini",
        model_name="gemini-2.5-flash",
        conversion_version="v1",
        created_at=now,
    )

    fake_client = AsyncMock()
    fake_client.list_credit_accounts = AsyncMock(return_value=[inc_acct, pur_acct])
    fake_client.list_credit_ledger_entries = AsyncMock(return_value=[entry])

    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(id=org_id))
    db.execute = AsyncMock(return_value=_scalar_result(SimpleNamespace(id=bp_id)))
    app = _build_test_app(user=user, db=db, ledger_client=fake_client)

    with patch("app.api.billing._require_org_role", new=AsyncMock()):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r = await client.get(
                f"/api/v1/organizations/{org_id}/billing/credits",
                params={"include_entries": "true", "pool_type": "included", "limit": 10, "offset": 0},
            )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "provisioned"
    assert body["micro_credits_per_credit"] == 1_000_000
    assert body["byok_excluded"] is True
    assert body["included"]["available_micro_credits"] == 749_376_544
    assert body["included"]["available_credits"] == "749.376544"
    assert body["purchased"]["status"] == "closing"
    assert body["purchased"]["expired_micro_credits"] == 189_000_000
    assert body["purchased"]["available_credits"] == "0.000000"
    assert body["total_reserved_credits"] == "1.500000"
    assert len(body["entries"]) == 1
    assert body["entries"][0]["amount_credits"] == "0.123456"
    assert body["entries"][0]["provider"] == "gemini"
    assert "usd" not in body
    fake_client.list_credit_ledger_entries.assert_awaited_once()

    # Invalid pagination rejected (422)
    with patch("app.api.billing._require_org_role", new=AsyncMock()):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_bad = await client.get(
                f"/api/v1/organizations/{org_id}/billing/credits",
                params={"limit": 999},
            )
    assert r_bad.status_code == 422

    # RPC failure mapped safely to 503 (zero token leakage)
    fake_client.list_credit_accounts = AsyncMock(side_effect=CreditLedgerAuthError("bad v1.token"))
    with patch("app.api.billing._require_org_role", new=AsyncMock()):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_err = await client.get(f"/api/v1/organizations/{org_id}/billing/credits")
    assert r_err.status_code == 503
    assert "v1." not in r_err.text


@pytest.mark.asyncio
async def test_sessions_endpoint_separates_allowance_and_fifo_packs() -> None:
    org_id = uuid.uuid4()
    bp_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    user = CurrentUser(id=uuid.uuid4(), email="member@test.local")

    pack1 = SimpleNamespace(
        id=uuid.uuid4(),
        purchase_reference="pack_1",
        granted_sessions=100,
        consumed_sessions=20,
        status="active",
        purchased_at=now - timedelta(days=5),
    )
    pack2 = SimpleNamespace(
        id=uuid.uuid4(),
        purchase_reference="pack_2",
        granted_sessions=50,
        consumed_sessions=0,
        status="active",
        purchased_at=now - timedelta(days=1),
    )
    period = SimpleNamespace(
        id=bp_id,
        period_start=now - timedelta(days=10),
        period_end=now + timedelta(days=20),
    )

    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(id=org_id))
    db.execute = AsyncMock(
        side_effect=[
            _scalar_result(now),  # clock_timestamp
            _scalar_result(period),  # active_bp
            _scalar_result(None),  # unprovisioned SessionAllowance
            _scalar_result([pack1, pack2]),  # FIFO prepaid packs
        ]
    )
    app = _build_test_app(user=user, db=db)

    balance = OrganizationSessionBalance(
        organization_id=org_id,
        included_remaining=0,
        prepaid_remaining=130,
        active_pack_count=2,
        usable_now=False,
    )
    with (
        patch("app.api.billing._require_org_role", new=AsyncMock()),
        patch("app.api.billing.get_organization_session_balance", new=AsyncMock(return_value=balance)),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r = await client.get(f"/api/v1/organizations/{org_id}/billing/sessions")

    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "inactive_preserved"
    assert body["included_allowance_provisioned"] is False
    assert body["included_allowance"] is None
    assert body["prepaid_remaining"] == 130
    assert body["total_remaining"] == 130
    assert body["usable_now"] is False
    assert body["inactivity_preserves_prepaid_packs"] is True
    assert [p["purchase_reference"] for p in body["prepaid_packs"]] == ["pack_1", "pack_2"]


@pytest.mark.asyncio
async def test_trial_endpoint_active_expired_and_paid_superseded() -> None:
    org_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    user = CurrentUser(id=uuid.uuid4(), email="member@test.local")
    trial_sub = SimpleNamespace(
        current_period_start=now - timedelta(days=2),
        current_period_end=now + timedelta(days=5),
    )

    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(id=org_id))
    app = _build_test_app(user=user, db=db)

    # Active trial
    db.execute = AsyncMock(side_effect=[_scalar_result(now), _scalar_result(trial_sub)])
    active_decision = DashboardAccessDecision(
        organization_id=org_id,
        can_read=True,
        can_mutate=True,
        is_read_only=False,
        is_trial=True,
        is_paid=False,
        reason="trial_active",
    )
    with (
        patch("app.api.billing._require_org_role", new=AsyncMock()),
        patch("app.api.billing.resolve_dashboard_access", new=AsyncMock(return_value=active_decision)),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r = await client.get(f"/api/v1/organizations/{org_id}/billing/trial")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "active"
    assert body["trial_inference_provider"] == "groq"
    assert body["ai_available"] is True
    assert body["is_read_only"] is False
    assert body["remaining_seconds"] == 5 * 86400

    # Expired trial
    expired_sub = SimpleNamespace(
        current_period_start=now - timedelta(days=8),
        current_period_end=now - timedelta(days=1),
    )
    db.execute = AsyncMock(side_effect=[_scalar_result(now), _scalar_result(expired_sub)])
    expired_decision = DashboardAccessDecision(
        organization_id=org_id,
        can_read=True,
        can_mutate=False,
        is_read_only=True,
        is_trial=True,
        is_paid=False,
        reason="trial_expired_read_only",
    )
    with (
        patch("app.api.billing._require_org_role", new=AsyncMock()),
        patch("app.api.billing.resolve_dashboard_access", new=AsyncMock(return_value=expired_decision)),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r2 = await client.get(f"/api/v1/organizations/{org_id}/billing/trial")
    assert r2.status_code == 200
    assert r2.json()["status"] == "expired"
    assert r2.json()["is_read_only"] is True
    assert r2.json()["ai_available"] is False
    assert r2.json()["remaining_seconds"] == 0

    # Superseded by paid subscription
    db.execute = AsyncMock(side_effect=[_scalar_result(now), _scalar_result(expired_sub)])
    paid_decision = DashboardAccessDecision(
        organization_id=org_id,
        can_read=True,
        can_mutate=True,
        is_read_only=False,
        is_trial=False,
        is_paid=True,
        reason="paid_subscription_active",
    )
    with (
        patch("app.api.billing._require_org_role", new=AsyncMock()),
        patch("app.api.billing.resolve_dashboard_access", new=AsyncMock(return_value=paid_decision)),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r3 = await client.get(f"/api/v1/organizations/{org_id}/billing/trial")
    assert r3.status_code == 200
    assert r3.json()["status"] == "superseded_by_paid"
    assert r3.json()["paid_subscription_active"] is True
    assert r3.json()["ai_available"] is True
