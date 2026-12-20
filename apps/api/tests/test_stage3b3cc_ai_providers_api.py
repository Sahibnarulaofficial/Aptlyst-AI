"""Stage 3B.3-C-C-B tests: Organization-scoped BYOK AI provider settings API.

Covers:
- Authentication & RBAC (401 unauth, 404 non-member/cross-org, member read-only, admin/owner write)
- Paid-plan entitlement gating (active, past_due within grace, free/trialing/expired/blocked/inactive/ambiguous)
- Revocation always allowed for admin/owner even after subscription expiry
- Validation endpoint outcomes (VALID, INVALID, RATE_LIMITED, TIMEOUT, PROVIDER_UNAVAILABLE, VALIDATOR_NOT_CONFIGURED)
- Encryption, metadata-only GET (never decrypts), atomic replace, encryption failure rollback, idempotent DELETE
- Strict secret-leakage sentinel checks across 2xx, 4xx, 5xx, 422 RequestValidationError, and logs
- Regression check that ordinary non-secret RequestValidationError behavior still works
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pydantic import SecretStr

from app.auth.dependencies import CurrentUser, get_current_user
from app.config import settings
from app.db.session import get_db
from app.main import app
from app.models.ai_provider_key import OrganizationAIProviderKey
from app.models.billing import OrganizationBillingPeriod
from app.models.organization import MemberRole, OrganizationMember
from app.models.subscription import Subscription, SubscriptionStatus
from app.security.byok_encryption import BYOKEncryptionError, EncryptedBYOKPayload
from app.services.llm.byok_validator import (
    BYOKKeyValidator,
    BYOKValidationResult,
    BYOKValidationStatus,
    get_byok_key_validator,
)


SENTINEL_SECRET = "sk-SENTINEL-SUPER-SECRET-TOKEN-99887766"


class _StubValidator(BYOKKeyValidator):
    def __init__(self, status: BYOKValidationStatus, message: str = "stub") -> None:
        self.status = status
        self.message = message
        self.calls: list[tuple[str, str]] = []

    async def validate_key(self, *, provider: str, api_key: SecretStr) -> BYOKValidationResult:
        self.calls.append((provider, api_key.get_secret_value()))
        return BYOKValidationResult(status=self.status, message=self.message)


def _make_period(
    org_id: uuid.UUID,
    *,
    plan_tier: str = "starter",
    is_active: bool = True,
    is_blocked: bool = False,
    now: datetime | None = None,
    end_delta: timedelta = timedelta(days=30),
) -> OrganizationBillingPeriod:
    t = now or datetime.now(timezone.utc)
    return OrganizationBillingPeriod(
        id=uuid.uuid4(),
        organization_id=org_id,
        plan_tier=plan_tier,
        period_start=t - timedelta(days=1),
        period_end=t + end_delta,
        monthly_token_quota=100_000,
        tokens_used=0,
        tokens_reserved=0,
        cost_micros_used=0,
        cost_micros_reserved=0,
        is_active=is_active,
        is_blocked=is_blocked,
    )


def _make_subscription(
    org_id: uuid.UUID,
    *,
    status: SubscriptionStatus = SubscriptionStatus.active,
    plan_tier: str = "starter",
    environment: str = "test",
    now: datetime | None = None,
    end_delta: timedelta = timedelta(days=30),
    past_due_since: datetime | None = None,
) -> Subscription:
    t = now or datetime.now(timezone.utc)
    return Subscription(
        id=uuid.uuid4(),
        organization_id=org_id,
        provider="razorpay",
        provider_customer_id=f"cust_{org_id.hex[:8]}",
        provider_subscription_id=f"sub_{org_id.hex[:8]}",
        environment=environment,
        plan_tier=plan_tier,
        status=status,
        current_period_start=t - timedelta(days=1),
        current_period_end=t + end_delta,
        past_due_since=past_due_since,
    )


class _InMemoryByokDb:
    """Minimal AsyncSession double supporting org RBAC, entitlements, and BYOK keys."""

    def __init__(
        self,
        *,
        memberships: list[OrganizationMember] | None = None,
        billing_periods: list[OrganizationBillingPeriod] | None = None,
        subscriptions: list[Subscription] | None = None,
        keys: list[OrganizationAIProviderKey] | None = None,
    ) -> None:
        self.memberships = list(memberships or [])
        self.billing_periods = list(billing_periods or [])
        self.subscriptions = list(subscriptions or [])
        self.keys = list(keys or [])
        self.committed = False
        self.rolled_back = False

    def add(self, obj: Any) -> None:
        if isinstance(obj, OrganizationAIProviderKey):
            self.keys.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True

    async def refresh(self, obj: Any) -> None:
        if isinstance(obj, OrganizationAIProviderKey):
            now = datetime.now(timezone.utc)
            if obj.created_at is None:
                obj.created_at = now
            if obj.updated_at is None:
                obj.updated_at = now

    async def execute(self, stmt: Any):
        sql = str(stmt)
        params = stmt.compile().params
        res = MagicMock()

        if "organization_members" in sql:
            org_id = params.get("organization_id_1")
            user_id = params.get("user_id_1")
            found = next(
                (m for m in self.memberships if m.organization_id == org_id and m.user_id == user_id),
                None,
            )
            res.scalar_one_or_none.return_value = found
            return res

        if "organization_billing_periods" in sql:
            org_id = params.get("organization_id_1")
            active_periods = [
                p for p in self.billing_periods if p.organization_id == org_id and p.is_active
            ]
            res.scalar_one_or_none.return_value = active_periods[0] if active_periods else None
            return res

        if "subscriptions" in sql:
            org_id = params.get("organization_id_1")
            subs = [s for s in self.subscriptions if s.organization_id == org_id]
            res.scalars.return_value.all.return_value = subs
            return res

        if "organization_ai_provider_keys" in sql:
            org_id = params.get("organization_id_1")
            provider = params.get("provider_1")
            status_val = params.get("status_1")
            rows = [k for k in self.keys if k.organization_id == org_id]
            if provider is not None:
                rows = [k for k in rows if k.provider == provider]
            if status_val is not None:
                rows = [k for k in rows if k.status == status_val]
            rows.sort(
                key=lambda k: k.created_at or datetime.min.replace(tzinfo=timezone.utc),
                reverse=True,
            )
            res.scalars.return_value.all.return_value = rows
            res.scalar_one_or_none.return_value = rows[0] if rows else None
            return res

        res.scalar_one_or_none.return_value = None
        res.scalars.return_value.all.return_value = []
        return res


def _fake_encrypted() -> EncryptedBYOKPayload:
    return EncryptedBYOKPayload(
        encrypted_secret=b"ct-bytes-0123456789",
        encrypted_dek=b"dek-bytes-0123456789",
        nonce=b"\x01" * 12,
        kek_version="v1",
    )


def _make_membership(org_id: uuid.UUID, user_id: uuid.UUID, role: MemberRole) -> OrganizationMember:
    return OrganizationMember(
        organization_id=org_id,
        user_id=user_id,
        role=role,
    )


def _make_key_row(
    org_id: uuid.UUID,
    *,
    provider: str = "openai",
    status: str = "active",
    revoked_at: datetime | None = None,
) -> OrganizationAIProviderKey:
    now = datetime.now(timezone.utc)
    return OrganizationAIProviderKey(
        id=uuid.uuid4(),
        organization_id=org_id,
        provider=provider,
        encrypted_secret=b"ciphertext",
        encrypted_dek=b"wrapped-dek",
        nonce=b"\x02" * 12,
        kek_version="v1",
        status=status,
        last_validated_at=now,
        created_at=now,
        updated_at=now,
        revoked_at=revoked_at,
    )


async def _request(
    method: str,
    url: str,
    *,
    db: _InMemoryByokDb,
    user: CurrentUser | None,
    validator: BYOKKeyValidator | None = None,
    json: dict[str, Any] | None = None,
) -> httpx.Response:
    async def _override_db():
        yield db

    overrides: dict[Any, Any] = {get_db: _override_db}
    if user is not None:
        overrides[get_current_user] = lambda: user
    if validator is not None:
        overrides[get_byok_key_validator] = lambda: validator

    prev = dict(app.dependency_overrides)
    app.dependency_overrides.update(overrides)
    try:
        with patch("app.api.ai_providers.acquire_advisory_lock", new=AsyncMock()):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.request(method, url, json=json)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev)


@pytest.mark.asyncio
async def test_unauthenticated_requests_rejected_401() -> None:
    org_id = uuid.uuid4()
    db = _InMemoryByokDb()
    for method, path, payload in [
        ("GET", f"/api/v1/organizations/{org_id}/ai-providers", None),
        ("POST", f"/api/v1/organizations/{org_id}/ai-providers/validate", {"provider": "openai", "api_key": SENTINEL_SECRET}),
        ("PUT", f"/api/v1/organizations/{org_id}/ai-providers/openai", {"api_key": SENTINEL_SECRET}),
        ("DELETE", f"/api/v1/organizations/{org_id}/ai-providers/openai", None),
    ]:
        resp = await _request(method, path, db=db, user=None, json=payload)
        assert resp.status_code == 401
        assert SENTINEL_SECRET not in resp.text


@pytest.mark.asyncio
async def test_non_member_and_cross_org_rejected_404() -> None:
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    user_id = uuid.uuid4()
    user = CurrentUser(id=user_id, email="user@example.com")
    db = _InMemoryByokDb(
        memberships=[_make_membership(org_a, user_id, MemberRole.owner)],
        billing_periods=[_make_period(org_b)],
        subscriptions=[_make_subscription(org_b)],
        keys=[_make_key_row(org_b, provider="openai", status="active")],
    )
    validator = _StubValidator(BYOKValidationStatus.VALID)
    for method, path, payload in [
        ("GET", f"/api/v1/organizations/{org_b}/ai-providers", None),
        ("POST", f"/api/v1/organizations/{org_b}/ai-providers/validate", {"provider": "openai", "api_key": SENTINEL_SECRET}),
        ("PUT", f"/api/v1/organizations/{org_b}/ai-providers/openai", {"api_key": SENTINEL_SECRET}),
        ("DELETE", f"/api/v1/organizations/{org_b}/ai-providers/openai", None),
    ]:
        resp = await _request(method, path, db=db, user=user, validator=validator, json=payload)
        assert resp.status_code == 404
        assert SENTINEL_SECRET not in resp.text


@pytest.mark.asyncio
async def test_member_can_list_metadata_but_cannot_mutate() -> None:
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()
    user = CurrentUser(id=user_id, email="member@example.com")
    db = _InMemoryByokDb(
        memberships=[_make_membership(org_id, user_id, MemberRole.member)],
        billing_periods=[_make_period(org_id)],
        subscriptions=[_make_subscription(org_id)],
        keys=[_make_key_row(org_id, provider="openai", status="active")],
    )
    validator = _StubValidator(BYOKValidationStatus.VALID)

    with patch("app.security.byok_encryption.decrypt_byok_secret") as mock_decrypt:
        resp_get = await _request("GET", f"/api/v1/organizations/{org_id}/ai-providers", db=db, user=user)
        assert resp_get.status_code == 200
        mock_decrypt.assert_not_called()

    data = resp_get.json()
    assert [row["provider"] for row in data] == ["openai", "gemini", "claude"]
    openai_row = data[0]
    assert openai_row["status"] == "active"
    assert openai_row["is_configured"] is True
    for forbidden in ("encrypted_secret", "encrypted_dek", "nonce", "kek_version", "api_key", "secret"):
        assert forbidden not in openai_row

    for method, path, payload in [
        ("POST", f"/api/v1/organizations/{org_id}/ai-providers/validate", {"provider": "openai", "api_key": SENTINEL_SECRET}),
        ("PUT", f"/api/v1/organizations/{org_id}/ai-providers/openai", {"api_key": SENTINEL_SECRET}),
        ("DELETE", f"/api/v1/organizations/{org_id}/ai-providers/openai", None),
    ]:
        resp = await _request(method, path, db=db, user=user, validator=validator, json=payload)
        assert resp.status_code == 403
        assert SENTINEL_SECRET not in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("period", "subs", "expected_status"),
    [
        # Free tier -> forbidden
        (lambda o: _make_period(o, plan_tier="free"), lambda o: [], 403),
        # Trialing subscription -> forbidden
        (lambda o: _make_period(o, plan_tier="starter"), lambda o: [_make_subscription(o, status=SubscriptionStatus.trialing)], 403),
        # Expired billing period -> forbidden
        (lambda o: _make_period(o, plan_tier="starter", end_delta=timedelta(minutes=-5)), lambda o: [_make_subscription(o, status=SubscriptionStatus.active)], 403),
        # Blocked billing period -> forbidden
        (lambda o: _make_period(o, plan_tier="starter", is_blocked=True), lambda o: [_make_subscription(o, status=SubscriptionStatus.active)], 403),
        # Canceled / paused / unpaid / incomplete -> forbidden
        (lambda o: _make_period(o, plan_tier="starter"), lambda o: [_make_subscription(o, status=SubscriptionStatus.canceled)], 403),
        (lambda o: _make_period(o, plan_tier="starter"), lambda o: [_make_subscription(o, status=SubscriptionStatus.paused)], 403),
        (lambda o: _make_period(o, plan_tier="starter"), lambda o: [_make_subscription(o, status=SubscriptionStatus.unpaid)], 403),
        (lambda o: _make_period(o, plan_tier="starter"), lambda o: [_make_subscription(o, status=SubscriptionStatus.incomplete)], 403),
        # Missing subscription -> forbidden
        (lambda o: _make_period(o, plan_tier="starter"), lambda o: [], 403),
        # Ambiguous multiple active subscriptions -> forbidden
        (
            lambda o: _make_period(o, plan_tier="starter"),
            lambda o: [
                _make_subscription(o, status=SubscriptionStatus.active),
                _make_subscription(o, status=SubscriptionStatus.active),
            ],
            403,
        ),
        # Past due without past_due_since anchor -> forbidden
        (lambda o: _make_period(o, plan_tier="starter"), lambda o: [_make_subscription(o, status=SubscriptionStatus.past_due, past_due_since=None)], 403),
        # Past due within grace -> allowed
        (
            lambda o: _make_period(o, plan_tier="starter"),
            lambda o: [_make_subscription(o, status=SubscriptionStatus.past_due, past_due_since=datetime.now(timezone.utc) - timedelta(hours=1))],
            200,
        ),
        # Active paid -> allowed
        (lambda o: _make_period(o, plan_tier="starter"), lambda o: [_make_subscription(o, status=SubscriptionStatus.active)], 200),
    ],
)
async def test_paid_entitlement_enforced_for_validate_and_upsert(period, subs, expected_status: int) -> None:
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()
    user = CurrentUser(id=user_id, email="admin@example.com")
    db = _InMemoryByokDb(
        memberships=[_make_membership(org_id, user_id, MemberRole.admin)],
        billing_periods=[period(org_id)],
        subscriptions=subs(org_id),
    )
    validator = _StubValidator(BYOKValidationStatus.VALID)

    resp_val = await _request(
        "POST",
        f"/api/v1/organizations/{org_id}/ai-providers/validate",
        db=db,
        user=user,
        validator=validator,
        json={"provider": "openai", "api_key": SENTINEL_SECRET},
    )
    assert resp_val.status_code == expected_status
    assert SENTINEL_SECRET not in resp_val.text

    with patch("app.api.ai_providers.encrypt_byok_secret", return_value=_fake_encrypted()):
        resp_put = await _request(
            "PUT",
            f"/api/v1/organizations/{org_id}/ai-providers/openai",
            db=db,
            user=user,
            validator=validator,
            json={"api_key": SENTINEL_SECRET},
        )
    assert resp_put.status_code == expected_status
    assert SENTINEL_SECRET not in resp_put.text


@pytest.mark.asyncio
async def test_revoke_allowed_after_subscription_expiry_and_idempotent() -> None:
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()
    user = CurrentUser(id=user_id, email="admin@example.com")
    existing = _make_key_row(org_id, provider="openai", status="active")
    db = _InMemoryByokDb(
        memberships=[_make_membership(org_id, user_id, MemberRole.admin)],
        billing_periods=[_make_period(org_id, plan_tier="starter", end_delta=timedelta(days=-10))],
        subscriptions=[_make_subscription(org_id, status=SubscriptionStatus.canceled)],
        keys=[existing],
    )

    resp1 = await _request("DELETE", f"/api/v1/organizations/{org_id}/ai-providers/openai", db=db, user=user)
    assert resp1.status_code == 200
    assert resp1.json()["status"] == "revoked"
    assert resp1.json()["is_configured"] is False
    assert existing.status == "revoked"
    assert existing.revoked_at is not None

    resp2 = await _request("DELETE", f"/api/v1/organizations/{org_id}/ai-providers/openai", db=db, user=user)
    assert resp2.status_code == 200
    assert resp2.json()["status"] == "revoked"
    assert resp2.json()["is_configured"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("val_status", "expected_http"),
    [
        (BYOKValidationStatus.VALID, 200),
        (BYOKValidationStatus.INVALID, 400),
        (BYOKValidationStatus.RATE_LIMITED, 429),
        (BYOKValidationStatus.TIMEOUT, 504),
        (BYOKValidationStatus.PROVIDER_UNAVAILABLE, 503),
        (BYOKValidationStatus.VALIDATOR_NOT_CONFIGURED, 503),
    ],
)
async def test_validation_outcomes_and_no_persist_on_failure(val_status: BYOKValidationStatus, expected_http: int) -> None:
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()
    user = CurrentUser(id=user_id, email="owner@example.com")
    db = _InMemoryByokDb(
        memberships=[_make_membership(org_id, user_id, MemberRole.owner)],
        billing_periods=[_make_period(org_id)],
        subscriptions=[_make_subscription(org_id)],
    )
    validator = _StubValidator(val_status, message=f"detail-{SENTINEL_SECRET}")

    resp_val = await _request(
        "POST",
        f"/api/v1/organizations/{org_id}/ai-providers/validate",
        db=db,
        user=user,
        validator=validator,
        json={"provider": "gemini", "api_key": SENTINEL_SECRET},
    )
    assert resp_val.status_code == expected_http
    assert SENTINEL_SECRET not in resp_val.text

    with patch("app.api.ai_providers.encrypt_byok_secret", return_value=_fake_encrypted()):
        resp_put = await _request(
            "PUT",
            f"/api/v1/organizations/{org_id}/ai-providers/gemini",
            db=db,
            user=user,
            validator=validator,
            json={"api_key": SENTINEL_SECRET},
        )
    assert resp_put.status_code == expected_http
    assert SENTINEL_SECRET not in resp_put.text
    if expected_http != 200:
        assert db.keys == []
    else:
        assert len(db.keys) == 1
        assert db.keys[0].status == "active"


@pytest.mark.asyncio
async def test_upsert_replaces_prior_active_and_encryption_failure_preserves_existing(caplog: pytest.LogCaptureFixture) -> None:
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()
    user = CurrentUser(id=user_id, email="owner@example.com")
    prior = _make_key_row(org_id, provider="claude", status="active")
    db = _InMemoryByokDb(
        memberships=[_make_membership(org_id, user_id, MemberRole.owner)],
        billing_periods=[_make_period(org_id)],
        subscriptions=[_make_subscription(org_id)],
        keys=[prior],
    )
    validator = _StubValidator(BYOKValidationStatus.VALID)

    with caplog.at_level(logging.ERROR):
        with patch(
            "app.api.ai_providers.encrypt_byok_secret",
            side_effect=BYOKEncryptionError(f"boom {SENTINEL_SECRET}"),
        ):
            resp_err = await _request(
                "PUT",
                f"/api/v1/organizations/{org_id}/ai-providers/claude",
                db=db,
                user=user,
                validator=validator,
                json={"api_key": SENTINEL_SECRET},
            )
    assert resp_err.status_code == 503
    assert SENTINEL_SECRET not in resp_err.text
    assert SENTINEL_SECRET not in caplog.text
    assert prior.status == "active"
    assert len(db.keys) == 1

    with patch("app.api.ai_providers.encrypt_byok_secret", return_value=_fake_encrypted()):
        resp_ok = await _request(
            "PUT",
            f"/api/v1/organizations/{org_id}/ai-providers/claude",
            db=db,
            user=user,
            validator=validator,
            json={"api_key": SENTINEL_SECRET},
        )
    assert resp_ok.status_code == 200
    assert SENTINEL_SECRET not in resp_ok.text
    assert prior.status == "revoked"
    assert prior.revoked_at is not None
    assert len([k for k in db.keys if k.status == "active"]) == 1


@pytest.mark.asyncio
async def test_validation_error_422_strips_secret_input_and_ctx() -> None:
    org_id = uuid.uuid4()
    user = CurrentUser(id=uuid.uuid4(), email="owner@example.com")
    db = _InMemoryByokDb()

    # Blank / unsupported provider payloads with sentinel secret must not echo input/ctx
    resp1 = await _request(
        "POST",
        f"/api/v1/organizations/{org_id}/ai-providers/validate",
        db=db,
        user=user,
        json={"provider": "groq", "api_key": SENTINEL_SECRET},
    )
    assert resp1.status_code == 422
    assert SENTINEL_SECRET not in resp1.text
    for err in resp1.json()["detail"]:
        assert "input" not in err
        assert "ctx" not in err

    # Blank api_key triggers custom validator ValueError
    resp2 = await _request(
        "PUT",
        f"/api/v1/organizations/{org_id}/ai-providers/openai",
        db=db,
        user=user,
        json={"api_key": "   "},
    )
    assert resp2.status_code == 422
    for err in resp2.json()["detail"]:
        assert "input" not in err
        assert "ctx" not in err


@pytest.mark.asyncio
async def test_groq_rejected_on_path_parameter() -> None:
    org_id = uuid.uuid4()
    user = CurrentUser(id=uuid.uuid4(), email="owner@example.com")
    db = _InMemoryByokDb()
    resp = await _request(
        "PUT",
        f"/api/v1/organizations/{org_id}/ai-providers/groq",
        db=db,
        user=user,
        json={"api_key": SENTINEL_SECRET},
    )
    assert resp.status_code == 400
    assert SENTINEL_SECRET not in resp.text


@pytest.mark.asyncio
async def test_default_validator_fails_closed() -> None:
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()
    user = CurrentUser(id=user_id, email="owner@example.com")
    db = _InMemoryByokDb(
        memberships=[_make_membership(org_id, user_id, MemberRole.owner)],
        billing_periods=[_make_period(org_id)],
        subscriptions=[_make_subscription(org_id)],
    )
    resp = await _request(
        "POST",
        f"/api/v1/organizations/{org_id}/ai-providers/validate",
        db=db,
        user=user,
        validator=None,
        json={"provider": "openai", "api_key": SENTINEL_SECRET},
    )
    assert resp.status_code == 503
    assert SENTINEL_SECRET not in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runtime_env", "sub_env", "expected_status"),
    [
        # Production requires strictly 'live'
        ("production", "live", 200),
        ("production", "test", 403),
        ("production", None, 403),
        ("production", "", 403),
        # Non-production requires strictly 'test'
        ("test", "test", 200),
        ("test", "live", 403),
        ("test", None, 403),
        ("test", "", 403),
        ("test", "legacy", 403),
        # Unknown runtime environment fails closed
        ("unknown_env", "test", 403),
    ],
)
async def test_adr006_environment_isolation_matrix(
    monkeypatch: pytest.MonkeyPatch,
    runtime_env: str,
    sub_env: str | None,
    expected_status: int,
) -> None:
    """Enforce strict ADR-006 provenance matching between runtime and subscription env."""
    monkeypatch.setattr(settings, "environment", runtime_env)
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()
    user = CurrentUser(id=user_id, email="owner@example.com")
    sub = _make_subscription(org_id, environment="placeholder")
    sub.environment = sub_env  # type: ignore[assignment]
    db = _InMemoryByokDb(
        memberships=[_make_membership(org_id, user_id, MemberRole.owner)],
        billing_periods=[_make_period(org_id)],
        subscriptions=[sub],
    )
    validator = _StubValidator(BYOKValidationStatus.VALID)

    resp_val = await _request(
        "POST",
        f"/api/v1/organizations/{org_id}/ai-providers/validate",
        db=db,
        user=user,
        validator=validator,
        json={"provider": "openai", "api_key": SENTINEL_SECRET},
    )
    assert resp_val.status_code == expected_status
    assert SENTINEL_SECRET not in resp_val.text

    with patch("app.api.ai_providers.encrypt_byok_secret", return_value=_fake_encrypted()):
        resp_put = await _request(
            "PUT",
            f"/api/v1/organizations/{org_id}/ai-providers/openai",
            db=db,
            user=user,
            validator=validator,
            json={"api_key": SENTINEL_SECRET},
        )
    assert resp_put.status_code == expected_status
    assert SENTINEL_SECRET not in resp_put.text
