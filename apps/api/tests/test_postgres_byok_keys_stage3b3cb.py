"""PostgreSQL 16 integration & migration tests for Stage 3B.3-C-B BYOK credential storage.

Executed in GitHub Actions against a disposable PostgreSQL 16 database.
Skipped locally unless POSTGRES_TEST_URL / REQUIRE_POSTGRES_TESTS=1 is configured.
"""

from __future__ import annotations

from datetime import datetime, timezone
import uuid

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError

from app.models.ai_provider_key import OrganizationAIProviderKey
from app.models.organization import Organization
from app.security.byok_encryption import (
    EnvKeyringKEKProvider,
    decrypt_byok_secret,
    encrypt_byok_secret,
)
from tests.postgres_api_test_helper import (
    SKIP_IF_OPTIONAL_POSTGRES,
    cleanup_test_organizations,
    create_verified_async_session_factory,
    resolve_verified_async_pg_engine,
)
from tests.postgres_test_guard import resolve_verified_pg_engine

pytestmark = [SKIP_IF_OPTIONAL_POSTGRES, pytest.mark.pg_stage3b3cb_integration]


@pytest_asyncio.fixture
async def pg16_session_factory():
    engine, _, _ = await resolve_verified_async_pg_engine()
    session_factory = create_verified_async_session_factory(engine)
    created_orgs: list[uuid.UUID] = []
    try:
        yield session_factory, created_orgs
    finally:
        await cleanup_test_organizations(session_factory, created_orgs)
        await engine.dispose()


def test_pg16_byok_migration_downgrade_and_reupgrade() -> None:
    """Verify Alembic downgrade f9a0b1c2d3e8 -> e8f9a0b1c2d7 -> c6d7e8f9a0b5 -> b5c6d7e8f9a4 and clean re-upgrade."""
    engine, _, _ = resolve_verified_pg_engine()
    cfg = AlembicConfig("alembic.ini")
    try:
        with engine.connect() as conn:
            versions = [
                r[0]
                for r in conn.execute(text("SELECT version_num FROM alembic_version")).fetchall()
            ]
            assert versions == ["f9a0b1c2d3e8"]

        alembic_command.downgrade(cfg, "b5c6d7e8f9a4")
        with engine.connect() as conn:
            exists = conn.execute(
                text("SELECT to_regclass('public.organization_ai_provider_keys')")
            ).scalar_one()
            assert exists is None

        alembic_command.upgrade(cfg, "head")
        with engine.connect() as conn:
            versions = [
                r[0]
                for r in conn.execute(text("SELECT version_num FROM alembic_version")).fetchall()
            ]
            assert versions == ["f9a0b1c2d3e8"]
            exists_after = conn.execute(
                text("SELECT to_regclass('public.organization_ai_provider_keys')")
            ).scalar_one()
            assert exists_after == "organization_ai_provider_keys"
    finally:
        alembic_command.upgrade(cfg, "head")
        engine.dispose()


@pytest.mark.asyncio
async def test_pg16_byok_constraints_fk_and_partial_unique_index(pg16_session_factory) -> None:
    """Verify CHECK constraints, partial unique active index, historical revoked rows, and ON DELETE RESTRICT."""
    session_factory, created_orgs = pg16_session_factory
    org_id = uuid.uuid4()
    created_orgs.append(org_id)
    now = datetime.now(timezone.utc)

    import os

    kek_provider = EnvKeyringKEKProvider(active_version="v1", keyring={"v1": os.urandom(32)})
    enc = encrypt_byok_secret(
        "sk-pg16-sentinel-key",
        organization_id=org_id,
        provider="openai",
        kek_provider=kek_provider,
    )

    async with session_factory() as db:
        db.add(Organization(id=org_id, name=f"BYOK PG16 Org {org_id.hex[:8]}"))
        await db.commit()

    # 1. Invalid provider / status / nonce / kek_version / revoked_at consistency rejected
    bad_rows = [
        dict(provider="groq", status="active", nonce=enc.nonce, kek_version="v1", revoked_at=None),
        dict(provider="openai", status="pending", nonce=enc.nonce, kek_version="v1", revoked_at=None),
        dict(provider="openai", status="active", nonce=b"short", kek_version="v1", revoked_at=None),
        dict(provider="openai", status="active", nonce=enc.nonce, kek_version="   ", revoked_at=None),
        dict(provider="openai", status="active", nonce=enc.nonce, kek_version="v1", revoked_at=now),
        dict(provider="openai", status="revoked", nonce=enc.nonce, kek_version="v1", revoked_at=None),
    ]
    for kwargs in bad_rows:
        async with session_factory() as db:
            db.add(
                OrganizationAIProviderKey(
                    id=uuid.uuid4(),
                    organization_id=org_id,
                    encrypted_secret=enc.encrypted_secret,
                    encrypted_dek=enc.encrypted_dek,
                    **kwargs,
                )
            )
            with pytest.raises(IntegrityError):
                await db.commit()
            await db.rollback()

    # 2. Multiple revoked historical rows + one active row for (org_id, openai) succeed
    async with session_factory() as db:
        db.add(
            OrganizationAIProviderKey(
                id=uuid.uuid4(),
                organization_id=org_id,
                provider="openai",
                encrypted_secret=enc.encrypted_secret,
                encrypted_dek=enc.encrypted_dek,
                nonce=enc.nonce,
                kek_version=enc.kek_version,
                status="revoked",
                revoked_at=now,
            )
        )
        db.add(
            OrganizationAIProviderKey(
                id=uuid.uuid4(),
                organization_id=org_id,
                provider="openai",
                encrypted_secret=enc.encrypted_secret,
                encrypted_dek=enc.encrypted_dek,
                nonce=enc.nonce,
                kek_version=enc.kek_version,
                status="revoked",
                revoked_at=now,
            )
        )
        active_id = uuid.uuid4()
        db.add(
            OrganizationAIProviderKey(
                id=active_id,
                organization_id=org_id,
                provider="openai",
                encrypted_secret=enc.encrypted_secret,
                encrypted_dek=enc.encrypted_dek,
                nonce=enc.nonce,
                kek_version=enc.kek_version,
                status="active",
                revoked_at=None,
            )
        )
        await db.commit()

    # 3. Second active row for same (org_id, openai) rejected by uq_org_active_ai_provider_key
    async with session_factory() as db:
        db.add(
            OrganizationAIProviderKey(
                id=uuid.uuid4(),
                organization_id=org_id,
                provider="openai",
                encrypted_secret=enc.encrypted_secret,
                encrypted_dek=enc.encrypted_dek,
                nonce=enc.nonce,
                kek_version=enc.kek_version,
                status="active",
                revoked_at=None,
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()

    # 4. Decrypt persisted ciphertext from PG16
    async with session_factory() as db:
        loaded = await db.get(OrganizationAIProviderKey, active_id)
        assert loaded is not None
        dec = decrypt_byok_secret(
            encrypted_secret=loaded.encrypted_secret,
            encrypted_dek=loaded.encrypted_dek,
            nonce=loaded.nonce,
            kek_version=loaded.kek_version,
            organization_id=loaded.organization_id,
            provider=loaded.provider,
            kek_provider=kek_provider,
        )
        assert dec.get_secret_value() == "sk-pg16-sentinel-key"

    # 5. ON DELETE RESTRICT blocks deleting Organization while key rows exist
    async with session_factory() as db:
        with pytest.raises(IntegrityError):
            await db.execute(
                text("DELETE FROM organizations WHERE id = :org_id"),
                {"org_id": org_id},
            )
            await db.commit()
        await db.rollback()

    # Clean up key rows so fixture cleanup can delete the test org cleanly
    async with session_factory() as db:
        await db.execute(
            text("DELETE FROM organization_ai_provider_keys WHERE organization_id = :org_id"),
            {"org_id": org_id},
        )
        await db.commit()


@pytest.mark.asyncio
async def test_pg16_byok_rls_enabled_and_untrusted_roles_denied(pg16_session_factory) -> None:
    """Verify RLS is enabled on organization_ai_provider_keys and anon/authenticated roles are denied."""
    session_factory, _ = pg16_session_factory
    async with session_factory() as db:
        rls_enabled = (
            await db.execute(
                text(
                    "SELECT rowsecurity FROM pg_tables "
                    "WHERE schemaname = 'public' AND tablename = 'organization_ai_provider_keys'"
                )
            )
        ).scalar_one()
        assert rls_enabled is True

        # Verify untrusted PostgREST client roles cannot SELECT from the table
        for role_name in ("anon", "authenticated"):
            await db.execute(text(f"SET LOCAL ROLE {role_name}"))
            with pytest.raises(ProgrammingError):
                await db.execute(
                    text("SELECT count(*) FROM organization_ai_provider_keys")
                )
            await db.rollback()
