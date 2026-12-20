"""PostgreSQL 16 integration & concurrency tests for Stage 3B.3-C-C BYOK settings API.

Executed in GitHub Actions against a disposable PostgreSQL 16 database.
Skipped locally unless POSTGRES_TEST_URL / REQUIRE_POSTGRES_TESTS=1 is configured.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from pydantic import SecretStr
from sqlalchemy import delete, select

from app.auth.dependencies import CurrentUser, get_current_user
from app.db.session import get_db
from app.main import app
from app.models.ai_provider_key import OrganizationAIProviderKey
from app.models.billing import OrganizationBillingPeriod
from app.models.organization import MemberRole, Organization, OrganizationMember
from app.models.subscription import Subscription, SubscriptionStatus
from app.security.byok_encryption import EnvKeyringKEKProvider, encrypt_byok_secret
from app.services.llm.byok_validator import (
    BYOKKeyValidator,
    BYOKValidationResult,
    BYOKValidationStatus,
    get_byok_key_validator,
)
from tests.postgres_api_test_helper import (
    SKIP_IF_OPTIONAL_POSTGRES,
    cleanup_test_organizations,
    create_verified_async_session_factory,
    resolve_verified_async_pg_engine,
)

pytestmark = [SKIP_IF_OPTIONAL_POSTGRES, pytest.mark.pg_stage3b3cc_integration]


class _AlwaysValidValidator(BYOKKeyValidator):
    async def validate_key(self, *, provider: str, api_key: SecretStr) -> BYOKValidationResult:
        return BYOKValidationResult(status=BYOKValidationStatus.VALID, message="ok")


async def _cleanup_byok_orgs(session_factory, org_ids: list[uuid.UUID]) -> None:
    if not org_ids:
        return
    async with session_factory() as db:
        await db.execute(
            delete(OrganizationAIProviderKey).where(
                OrganizationAIProviderKey.organization_id.in_(org_ids)
            )
        )
        await db.execute(delete(Subscription).where(Subscription.organization_id.in_(org_ids)))
        await db.execute(
            delete(OrganizationMember).where(OrganizationMember.organization_id.in_(org_ids))
        )
        await db.commit()
    await cleanup_test_organizations(session_factory, org_ids)


@pytest_asyncio.fixture
async def pg16_env():
    engine, _, _ = await resolve_verified_async_pg_engine()
    session_factory = create_verified_async_session_factory(engine)
    created_orgs: list[uuid.UUID] = []
    kek_provider = EnvKeyringKEKProvider(active_version="v1", keyring={"v1": os.urandom(32)})
    try:
        yield session_factory, created_orgs, kek_provider
    finally:
        await _cleanup_byok_orgs(session_factory, created_orgs)
        await engine.dispose()


async def _seed_paid_org(
    session_factory,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    environment: str = "test",
) -> None:
    now = datetime.now(timezone.utc)
    async with session_factory() as db:
        db.add(Organization(id=org_id, name=f"BYOK API Org {org_id.hex[:8]}"))
        await db.flush()
        db.add(
            OrganizationMember(
                organization_id=org_id,
                user_id=user_id,
                role=MemberRole.owner,
            )
        )
        db.add(
            OrganizationBillingPeriod(
                id=uuid.uuid4(),
                organization_id=org_id,
                plan_tier="starter",
                period_start=now - timedelta(days=1),
                period_end=now + timedelta(days=30),
                monthly_token_quota=100_000,
                tokens_used=0,
                tokens_reserved=0,
                cost_micros_used=0,
                cost_micros_reserved=0,
                is_active=True,
                is_blocked=False,
            )
        )
        db.add(
            Subscription(
                id=uuid.uuid4(),
                organization_id=org_id,
                provider="razorpay",
                provider_customer_id=f"cust_{org_id.hex[:8]}",
                provider_subscription_id=f"sub_{org_id.hex[:8]}",
                merchant_account_id="ci_test_merchant",
                environment=environment,
                plan_tier="starter",
                status=SubscriptionStatus.active,
                current_period_start=now - timedelta(days=1),
                current_period_end=now + timedelta(days=30),
            )
        )
        await db.commit()


def _make_session_override(session_factory):
    async def _override_db():
        async with session_factory() as session:
            yield session

    return _override_db


@pytest.mark.asyncio
async def test_pg16_concurrent_upsert_and_revoke_preserve_single_active(pg16_env) -> None:
    """Concurrent PUTs and DELETEs serialize via ADR-005 L0A advisory lock with at most 1 active row."""
    session_factory, created_orgs, kek_provider = pg16_env
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()
    created_orgs.append(org_id)
    await _seed_paid_org(session_factory, org_id=org_id, user_id=user_id)

    prev = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = _make_session_override(session_factory)
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(id=user_id, email="owner@example.com")
    app.dependency_overrides[get_byok_key_validator] = lambda: _AlwaysValidValidator()

    def _enc(secret: str, *, organization_id: uuid.UUID, provider: str):
        return encrypt_byok_secret(
            secret,
            organization_id=organization_id,
            provider=provider,
            kek_provider=kek_provider,
        )

    try:
        with patch("app.api.ai_providers.encrypt_byok_secret", side_effect=_enc):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. Concurrent PUTs
                responses = await asyncio.gather(
                    *[
                        client.put(
                            f"/api/v1/organizations/{org_id}/ai-providers/openai",
                            json={"api_key": f"sk-concurrent-{i}"},
                        )
                        for i in range(4)
                    ]
                )
                assert all(r.status_code == 200 for r in responses)

                async with session_factory() as db:
                    rows = (
                        await db.execute(
                            select(OrganizationAIProviderKey).where(
                                OrganizationAIProviderKey.organization_id == org_id,
                                OrganizationAIProviderKey.provider == "openai",
                            )
                        )
                    ).scalars().all()
                assert len(rows) == 4
                assert len([r for r in rows if r.status == "active"]) == 1
                assert len([r for r in rows if r.status == "revoked"]) == 3

                # 2. Concurrent PUT + DELETE
                res_mix = await asyncio.gather(
                    client.put(
                        f"/api/v1/organizations/{org_id}/ai-providers/openai",
                        json={"api_key": "sk-race-put"},
                    ),
                    client.delete(f"/api/v1/organizations/{org_id}/ai-providers/openai"),
                )
                assert all(r.status_code == 200 for r in res_mix)

                async with session_factory() as db:
                    rows_after = (
                        await db.execute(
                            select(OrganizationAIProviderKey).where(
                                OrganizationAIProviderKey.organization_id == org_id,
                                OrganizationAIProviderKey.provider == "openai",
                            )
                        )
                    ).scalars().all()
                assert len([r for r in rows_after if r.status == "active"]) <= 1

                # 3. Concurrent DELETEs (idempotent)
                del_res = await asyncio.gather(
                    client.delete(f"/api/v1/organizations/{org_id}/ai-providers/openai"),
                    client.delete(f"/api/v1/organizations/{org_id}/ai-providers/openai"),
                )
                assert all(r.status_code == 200 for r in del_res)
                assert all(r.json()["status"] == "revoked" for r in del_res)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev)


@pytest.mark.asyncio
async def test_pg16_cross_org_isolation_under_privileged_role(pg16_env) -> None:
    """Server-side organization scoping isolates two organizations even when DB role bypasses RLS."""
    session_factory, created_orgs, kek_provider = pg16_env
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    org_live_in_ci = uuid.uuid4()
    user_a = uuid.uuid4()
    user_b = uuid.uuid4()
    user_live = uuid.uuid4()
    created_orgs.extend([org_a, org_b, org_live_in_ci])
    await _seed_paid_org(session_factory, org_id=org_a, user_id=user_a, environment="test")
    await _seed_paid_org(session_factory, org_id=org_b, user_id=user_b, environment="test")
    await _seed_paid_org(session_factory, org_id=org_live_in_ci, user_id=user_live, environment="live")

    prev = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = _make_session_override(session_factory)
    app.dependency_overrides[get_byok_key_validator] = lambda: _AlwaysValidValidator()

    def _enc(secret: str, *, organization_id: uuid.UUID, provider: str):
        return encrypt_byok_secret(
            secret,
            organization_id=organization_id,
            provider=provider,
            kek_provider=kek_provider,
        )

    try:
        with patch("app.api.ai_providers.encrypt_byok_secret", side_effect=_enc):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                app.dependency_overrides[get_current_user] = lambda: CurrentUser(id=user_a, email="a@example.com")
                r_put_a = await client.put(
                    f"/api/v1/organizations/{org_a}/ai-providers/openai",
                    json={"api_key": "sk-org-a-secret"},
                )
                assert r_put_a.status_code == 200

                # User B cannot read or mutate org A
                app.dependency_overrides[get_current_user] = lambda: CurrentUser(id=user_b, email="b@example.com")
                assert (await client.get(f"/api/v1/organizations/{org_a}/ai-providers")).status_code == 404
                assert (await client.delete(f"/api/v1/organizations/{org_a}/ai-providers/openai")).status_code == 404
                assert (
                    await client.put(
                        f"/api/v1/organizations/{org_a}/ai-providers/openai",
                        json={"api_key": "sk-cross-org"},
                    )
                ).status_code == 404

                # User B's own org sees openai as not_configured
                r_list_b = await client.get(f"/api/v1/organizations/{org_b}/ai-providers")
                assert r_list_b.status_code == 200
                openai_b = next(item for item in r_list_b.json() if item["provider"] == "openai")
                assert openai_b["is_configured"] is False
                assert openai_b["status"] == "not_configured"

                # ADR-006: live subscription provenance MUST be rejected in non-production CI
                app.dependency_overrides[get_current_user] = lambda: CurrentUser(id=user_live, email="live@example.com")
                r_live_denied = await client.put(
                    f"/api/v1/organizations/{org_live_in_ci}/ai-providers/openai",
                    json={"api_key": "sk-live-in-nonprod-must-fail"},
                )
                assert r_live_denied.status_code == 403
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev)


@pytest.mark.asyncio
async def test_pg16_encryption_failure_preserves_prior_active_row(pg16_env) -> None:
    """If encryption fails during replacement, the existing active row remains active in PostgreSQL."""
    session_factory, created_orgs, kek_provider = pg16_env
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()
    created_orgs.append(org_id)
    await _seed_paid_org(session_factory, org_id=org_id, user_id=user_id)

    prev = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = _make_session_override(session_factory)
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(id=user_id, email="owner@example.com")
    app.dependency_overrides[get_byok_key_validator] = lambda: _AlwaysValidValidator()

    def _enc(secret: str, *, organization_id: uuid.UUID, provider: str):
        return encrypt_byok_secret(
            secret,
            organization_id=organization_id,
            provider=provider,
            kek_provider=kek_provider,
        )

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            with patch("app.api.ai_providers.encrypt_byok_secret", side_effect=_enc):
                r1 = await client.put(
                    f"/api/v1/organizations/{org_id}/ai-providers/gemini",
                    json={"api_key": "sk-initial-key"},
                )
                assert r1.status_code == 200

            with patch("app.api.ai_providers.encrypt_byok_secret", side_effect=RuntimeError("kms down")):
                with pytest.raises(RuntimeError, match="kms down"):
                    await client.put(
                        f"/api/v1/organizations/{org_id}/ai-providers/gemini",
                        json={"api_key": "sk-replacement-key"},
                    )

            async with session_factory() as db:
                rows = (
                    await db.execute(
                        select(OrganizationAIProviderKey).where(
                            OrganizationAIProviderKey.organization_id == org_id,
                            OrganizationAIProviderKey.provider == "gemini",
                        )
                    )
                ).scalars().all()
            assert len(rows) == 1
            assert rows[0].status == "active"
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev)
